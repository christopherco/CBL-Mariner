# Pull request tests

Helpers for two workflows that test pull requests for Azure Linux 4.0, from
`microsoft/azurelinux` or from this repository. Each builds the packages of a pull request,
tests them in VMs and publishes a report in an issue of this repository:

- [`test-upstream-pull-request.md`](../../../../.github/workflows/test-upstream-pull-request.md):
  an agent chooses tests for the change, runs them and explains what fails.
- [`repeat-pull-request-tests.yml`](../../../../.github/workflows/repeat-pull-request-tests.yml)
  repeats these tests without AI. [Pull Request Status](../pull-request-status/README.md) starts
  it when a trusted pull request has a new commit.

Both begin with the jobs of
[`build-upstream-pull-request.yml`](../../../../.github/workflows/build-upstream-pull-request.yml):

1. `prepare` finds the components that the pull request changes, and gets the tests and
   results of earlier runs from the branch `pull-request-data`. If one of these runs has only
   just ended, it waits for up to five minutes until Pull Request Status has saved its results.
2. `issue` finds or creates the issue of the pull request.
3. `build` builds the components on native x86_64 and aarch64 runners. If an earlier run has
   built the same commit with the same `build.sh`, it takes the packages from there.
4. `system` makes a disk with Azure Linux 4.0 and the published packages for each architecture.

The next job starts two VMs for each architecture, one with the published packages and one
that is upgraded to the pull request. It runs the fixed checks in them, and then all tests of
earlier runs. In `test-upstream-pull-request`, the VMs then start over, and the agent chooses
further tests, runs them in both VMs and looks into failures.

The last job publishes the report. The outcomes are what `vm.py` recorded. The agent only adds
the scripts and reasons of its tests, the text around the table and the titles of the
problems. If it did not start or stopped early, `publish-without-agent` publishes the outcomes
without all of that. Pull Request Status then collects the results of all runs, and gives the
issue its title and text.

## Foreign code

New commits of [trusted pull requests](../pull-request-status/README.md#rules) get built and tested
without anyone looking at them first. For all others, a person has to start that. Both contain
foreign code that nobody has read completely, so the same applies to all of them:

- Builds run in a container. It needs more rights than usual for mock, so a build could break
  out of it. The jobs that build have no secrets, their token can only read, and
  `cache-mode: none` keeps them from leaving anything in the Actions cache for other workflows.
  Their packages are only used again for the same pull request.
- The packages are installed and run only in VMs. These can reach the internet, but not the
  runner. In `test-upstream-pull-request`, that job also holds a Copilot token.
- The jobs that may write to issues only handle text, and escape it.

## Files

| File | Purpose |
| ---- | ------- |
| `stop-commands.sh` | For scripts that print text of the pull request: keeps the runner from obeying commands in it. |
| `parse-input.sh` | Finds out which pull request somebody has entered, and accepts only the two repositories. |
| `checkout.sh` | Checks out a commit of the pull request. |
| `build.sh` | Builds the components in the azldev container. A failed build is a result to report. |
| `reuse-build.sh` | Downloads the packages that an earlier run built from the same commit in the same way. |
| `guest-disk.sh`, `guest.Dockerfile` | Make the disk with the published packages. |
| `setup-vms.sh`, `vm.Dockerfile` | Create the VMs, each in a container of its own, and run the fixed checks. |
| `checks/` | The fixed checks: `upgrade`, `boot`, `kernel-log` and `install`. |
| `vm.py` | Runs a script in the VMs and records the outcome, and repeats the tests of earlier runs. The agent's two tools call it. |
| `report.py` | Writes the report, one page with all scripts and logs that it links to, the results and scripts for Pull Request Status, and for the agent what is known before it starts. |

The action
[`publish-pull-request-tests`](../../../../.github/actions/publish-pull-request-tests/action.yml)
calls `report.py` and publishes what it writes.

## What counts as a failure

- A test that fails only with the packages of the pull request is a problem. If it fails with
  the published packages too, it is an old bug. The report mentions it, but it changes nothing.
- If a fixed check or a repeated test passed before and now fails with both builds, that is no
  old bug at first. If it failed with the published packages before, the pull request no longer
  fixes it, which is a problem. If it passed with both, something else may be wrong, such as the
  network. Then none of them counts on that architecture if it fails with both builds, and the
  report is incomplete. If the test still fails with the next commit, it is an old bug. A test
  that crashes the system only with the pull request always counts, and so does what the agent
  describes.
- The agent describes the problems. A test can show several. The agent can also call an old bug a
  problem, for example if the pull request claims to fix it.
- A problem stays open until all tests that show it pass, also in later runs. If one of them is
  an old bug on the other architecture, that does not keep the problem open. A report cannot be
  better than that, even if the run did not test the problem.
- A test that skips itself on one architecture and passes on the other one has passed. If it
  passes nowhere, a skip proves nothing.
- "Incomplete" means that a test gave no result, that an architecture could not be tested, or
  that the agent did not finish.

## How tests are repeated

- Every test that an agent has chosen runs again in all later runs: in new VMs, in the order in
  which the agents ran them, and on the same architectures. If an architecture could not be
  tested at that time, they are for it too, and may take an hour there. They also run with the
  published packages, because these can have changed since. The VMs start over before the first
  test of each agent, and after a test that leaves one of them unable to start.
- Only the tests are repeated, and not what the agent did in between. So each test has to
  install and create what it needs.
- If a test ends differently than in the last run, it runs a second time, and that result
  counts. The report shows both. The fixed checks work the same way. When the tests of the first
  three runs were tried again, 1 of 61 results had changed by accident.
- An agent corrects a test by using its name again. The new version replaces the old one. As
  soon as it has a result, those of the old one no longer count, not even if a repeat that did not
  know the new one delivers them later.
- If an agent stops early or its text is held back, its tests are not saved. If only its version
  of a repeated test failed, that counts as a test of its own, `<name>-changed`. The next agent
  learns which of these tests failed, and tests the same again. If the agent ran a repeated test
  as it was, that adds no other test, but the report shows if it failed that time. By going back
  to that version, the agent has given up its own, so failures of that do not count.
- To stop repeating a test, delete its directory in `tests/` on the branch `pull-request-data`. If
  it showed a problem, that stays open until you also correct its last result in `runs/`.

## Operating the workflows

- Start the agent with
  `gh workflow run test-upstream-pull-request.lock.yml -f pull_request=<number>`. The pull request
  can be from anyone and has to change 1 to 10 components.
- A number alone means `microsoft/azurelinux`. For a pull request of this repository, write
  `christopherco/CBL-Mariner#<number>`. The address from a browser works, too, but two runs only
  replace each other or wait for each other if both name the pull request in the same way.
- The pull request has to target `4.0`. To find out what it changes, it is compared with the
  `4.0` of upstream, because the one here can be behind.
- If a package with the same version and release has been published in the meantime, `upgrade`
  fails, and no other test can run. Rebase the pull request onto the newest `4.0` of upstream and
  render it again, so that it gets a higher release.
- For trusted pull requests, repeats start by themselves. To start one by hand, use
  `gh workflow run repeat-pull-request-tests.yml -f pull_request=<number>`. An agent has to have
  tested the pull request before, or somebody has to have
  [copied tests for it](../pull-request-status/README.md#operating-the-workflow). A new repeat
  cancels the one that is still running for the same pull request.
- Each pull request has one issue. Another run adds a comment that names the tested commit and
  says what became of the problems that earlier runs found.
- An agent looks for what the earlier tests leave out. For the same commit of libarchive, the
  first one found one problem, and the next two found three more each. So a report without
  failures does not prove that there are none.
- After the build, an agent's run took from 20 minutes to two hours. The tests of earlier runs
  add 15 minutes for libarchive and 40 for the kernel, because they are slow on the emulated
  aarch64. The agent can work for three hours, and GitHub stops the job after six.
- The packages are kept for seven days, so that another run for the same commit does not build
  them again, unless `build.sh` or its container has changed. Logs are kept for 90 days.
- The agent may spend 500 AI credits (`max-ai-credits`). In its first runs, for libarchive and
  the kernel, it used 160 to 350. Another model checks its text before it is published, and
  adds about 20, even if the agent never started.
- GitHub's runners have no KVM for aarch64, so these VMs are emulated. They show whether
  something works, but not how fast.
- If a job fails because of an outage, choose "Re-run failed jobs" on the page of the run.
- To test a change, push it to another branch and add `--ref <branch>` to these commands. The
  report then goes to an issue of its own, "Trial: PR ...", which does not show up on the pull
  request, and the earlier tests come from the branch `pull-request-data-trial`.
- After editing `test-upstream-pull-request.md`, run `gh aw compile test-upstream-pull-request` and
  commit the lock file with it.

## Tests

```bash
python3 -m pip install -r scripts/ci/components/pull-request-tests/tests/requirements.txt
python3 -m pytest scripts/ci/components/pull-request-tests/tests
```
