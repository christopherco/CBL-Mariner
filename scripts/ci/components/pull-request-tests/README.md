# Pull request tests

Helpers for the agentic workflow
[`test-upstream-pull-request.md`](../../../../.github/workflows/test-upstream-pull-request.md).
It takes the number of a pull request in `microsoft/azurelinux` that targets 4.0, builds
its packages, tests them in VMs and publishes a report in an issue of this repository:

1. `prepare` finds the components that the pull request changes.
2. `issue` finds or creates the issue of the pull request.
3. `build` builds the components on native x86_64 and aarch64 runners. If an earlier run has
   built the same commit with the same `build.sh`, it takes the packages from there.
4. `system` makes a disk with Azure Linux 4.0 and the published packages for each architecture.
5. `agent` first starts two VMs for each architecture, one with the published packages and one
   that is upgraded to the pull request, and runs the fixed checks in them. Then the agent
   chooses further tests, runs them in both VMs and looks into failures.
6. `publish_report` publishes the report. The outcomes are what `vm.py` recorded. The agent
   only adds the scripts and reasons of its tests, the text around the table and the titles of
   the problems. If it did not start or stopped early, `publish-without-agent` publishes the
   outcomes without all of that.

[Pull Request Status](../pull-request-status/README.md) then collects the results of all runs
and gives the issue its title and text.

The packages are installed and run only in VMs, because the agent's job holds a Copilot
token. The build jobs have a token that can only read.

| File | Purpose |
| ---- | ------- |
| `stop-commands.sh` | For scripts that print text of the pull request: keeps the runner from obeying commands in it. |
| `checkout.sh` | Checks out a commit of the pull request. |
| `build.sh` | Builds the components in the azldev container. A failed build is a result to report. |
| `reuse-build.sh` | Downloads the packages that an earlier run built from the same commit in the same way. |
| `guest-disk.sh`, `guest.Dockerfile` | Make the disk with the published packages. |
| `setup-vms.sh`, `vm.Dockerfile` | Create the VMs, each in a container of its own, and run the fixed checks. |
| `checks/` | The fixed checks: `upgrade`, `boot`, `kernel-log` and `install`. |
| `vm.py` | Runs a script in the VMs and records the outcome. The agent's two tools call it. |
| `report.py` | Writes the report, one page with all scripts and logs that it links to, and the results and scripts for Pull Request Status. |

The action
[`publish-pull-request-tests`](../../../../.github/actions/publish-pull-request-tests/action.yml)
calls `report.py` and publishes what it writes.

## What counts as a failure

- A test that fails only with the packages of the pull request is a problem. If it fails with
  the published packages too, it is an old bug. The report mentions it, but it changes nothing.
- The agent describes the problems. It can also call an old bug a problem, for example if the
  pull request claims to fix it.
- A problem stays open until all tests that show it pass, also in later runs.
- A test that skips itself on one architecture and passes on the other one has passed.
- "Incomplete" means that a test gave no result, that an architecture could not be tested, or
  that the agent did not finish.

## Operating the workflow

- Start it with `gh workflow run test-upstream-pull-request.lock.yml -f pull_request=<number>`.
  The pull request can be from anyone and has to change 1 to 10 components.
- Each pull request has one issue. Another run adds a comment that names the tested commit and
  says what became of the problems that earlier runs found.
- The agent chooses its tests anew in every run. For the same commit of libarchive, its first
  run found one regression and its second run four. So a report without failures does not
  prove that there are none.
- After the build, a run takes from 20 minutes to two hours. The packages are kept for seven
  days, so that another run for the same commit does not build them again, unless `build.sh`
  or its container has changed. Logs are kept for 90 days.
- The agent may spend 500 AI credits (`max-ai-credits`). In its first runs, for libarchive and
  the kernel, it used 160 to 350. Another model checks its text before it is published, and
  adds about 20, even if the agent never started.
- GitHub's runners have no KVM for aarch64, so these VMs are emulated. They show whether
  something works, but not how fast.
- If a job fails because of an outage, choose "Re-run failed jobs" on the page of the run.
- To test a change of the workflow, push it to another branch and add `--ref <branch>` to the
  command above. The report then goes to an issue of its own, "Trial: PR ...", which does not
  show up on the pull request.
- After editing the workflow, run `gh aw compile test-upstream-pull-request` and commit the
  lock file with it.

## Tests

```bash
python3 -m pip install -r scripts/ci/components/pull-request-tests/tests/requirements.txt
python3 -m pytest scripts/ci/components/pull-request-tests/tests
```
