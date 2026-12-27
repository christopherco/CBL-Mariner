# Check re-enablement

Helpers for the agentic workflow
[`reenable-component-checks.md`](../../../../.github/workflows/reenable-component-checks.md).
Every day it takes a few components from
[`component-check-disablement.toml`](../../../../base/comps/component-check-disablement.toml)
and starts one run for each:

1. `prepare` removes the component from the list and refreshes its lock and rendered spec.
2. `probe` builds that commit with `%check` enabled on x86_64 and aarch64.
3. The agent fixes the failures. It works on aarch64 if only that build fails, otherwise on x86_64.
4. `verify` rebuilds the agent's exact commit on fresh runners of both architectures
   and installs the packages in a clean mock root. The run's summary shows the end of
   the test output.
5. `judge` lets another model review the commit, the PR text and all build logs. It
   sees nothing of the agent's session or of earlier rounds.
6. A draft PR is opened only if the reviewer approves. If it objects, `revise` starts
   another run, in which the agent continues from the same commit with the findings.
   After the third rejection there is no PR; the findings are in the run's summary.

| File | Purpose |
| ---- | ------- |
| `select_components.py` | Picks the next components: still disabled upstream, no PR yet, and least recently attempted. |
| `container.sh` | Host side. Builds the Azure Linux 4 azldev image and runs a task in it. |
| `component-check.sh` | The tasks: `prepare`, `sources`, `build`, `buildroot`, `commit` and `verify`. |
| `koji-mock.cfg` | Gives all builds the environment of Azure Linux's Koji builders. |
| `candidate_scope.py` | Rejects a commit that changes another component or its version, disables `%check`, or adds a patch that is not in `git format-patch` format with its origin. |
| `judge.py`, `judge.md` | Collects what the reviewer may see, runs it with the instructions in `judge.md` and reads its verdict. |

## Operating the workflow

- `COMPONENTS_PER_DAY` and `MAX_OPEN_PULLS` in the `queue` job set the pace. A run in
  progress counts as an open PR.
- The PRs are for review only and are not merged here. Close a PR once its review is
  finished: it stays open until someone does, and ten open ones pause the queue.
- To attempt one component now, even while the queue is paused, run
  `gh workflow run reenable-component-checks.lock.yml -f component=<name>`. This is
  also the only way to retry a component whose PR was closed.
- If `verify` or `judge` fails because of an outage, choose "Re-run failed jobs" on the
  page of the run. That keeps the agent's work. If an earlier job fails, start the
  component again instead.
- The list in this fork's `4.0` only shrinks when that branch is synced from
  `microsoft/azurelinux`, so the queue also reads the list there and skips components
  that are no longer on it.
- GitHub holds the regular checks of a PR opened by `github-actions[bot]` until a
  maintainer approves them on the PR page.
- GitHub runs the schedule from the default branch only. To test a change, push it to
  another branch and add `--ref <branch>` to the command above. The packages always
  come from `4.0`.
- After editing the workflow, run `gh aw compile reenable-component-checks` and commit
  the lock file with it.

## Building like Koji

A component is on the list because its tests failed on Azure Linux's Koji builders, or
passed only sometimes (microsoft/azurelinux#20453). If they pass here, the agent looks
for the reason, and the PR says so if it finds none. To see the same failures as Koji,
the builds here share two properties of its builders:

- **A raised OOM score** that processes cannot lower, because the builders are pods. The
  tests of `containerd` depend on it (microsoft/azurelinux#20516). `container.sh` sets it.
- **No `TERM` and `SHELL`**, because the mock configuration on the builders replaces
  mock's default environment. The tests of `bats` need `TERM`
  (microsoft/azurelinux#21398). `koji-mock.cfg` does the same here, and the agent sets
  the missing variable in `%check`.

The second one is a mistake on the builders. Once they keep mock's defaults:

1. Delete `koji-mock.cfg`, the two places in `component-check.sh` that mention it, and
   the paragraphs about `TERM` and `SHELL` in the workflow's prompt, in `judge.md` and here.
2. Remove the overlays that `git grep "Koji's builders do not set" base/comps` finds.

## Running a task locally

This needs Docker and a clean checkout, and adds a commit to the current branch:

```bash
export COMPONENT=socat BASE_SHA="$(git rev-parse HEAD)"
container=scripts/ci/components/check-reenablement/container.sh
bash "$container" build .
bash "$container" run . prepare
bash "$container" run . verify
```

Logs are in `base/build/work/scratch/check-reenablement/`.

## Tests

```bash
python3 -m pip install -r scripts/ci/components/check-reenablement/tests/requirements.txt
python3 -m pytest scripts/ci/components/check-reenablement/tests
```
