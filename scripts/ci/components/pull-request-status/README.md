# Pull request status

Helpers for the workflow
[`pull-request-status.yml`](../../../../.github/workflows/pull-request-status.yml). It keeps one
issue in this repository for each pull request that was tested or checked here. The title
has the result, for example "❌ 4 problems: PR 21386 build(libarchive): bump release for
rebuild". The text has the state of all runs, the open problems and links to the logs, and
the reports are comments. A [dashboard](#dashboard) can show all of these pull requests at a
glance.

Three workflows deliver results:

| Workflow | What it does |
| -------- | ------------ |
| [Test Upstream Pull Request](../pull-request-tests/README.md) | An agent chooses tests and runs them in VMs. |
| [Repeat Pull Request Tests](../pull-request-tests/README.md#how-tests-are-repeated) | Repeats these tests for a new commit, without AI. |
| Check Compatibility | Compares the interfaces of the packages with the published ones. |

Pull Request Status runs whenever one of them starts or ends, and by hand. GitHub does not tell
it when a repeat ends that it has started itself. So the last job of each repeat starts it with
the number of that run, and it waits until the run has ended.

Nothing tells it about new commits, so it also has to run from time to time. GitHub leaves out
most runs of its schedule: in the first twelve hours, it started only one. So each call makes
sure that one run of
[Pull Request Status Timer](../../../../.github/workflows/pull-request-status-timer.yml) is
waiting. After 30 minutes, that starts the next call, and until then, it uses no runner. If it
breaks off, the next call starts another one. If somebody [turns it off](#operating-the-workflow),
it can take hours until a new commit is noticed.

Each call handles everything that is new:

1. It adds the results of finished runs to the branch `pull-request-data`.
2. It looks up the state and the newest commit of each pull request.
3. If an open, trusted pull request has a new commit, it starts Repeat Pull Request Tests.
4. It updates the issues that have changed, and closes those of closed pull requests.
5. If GitHub Pages is on, it publishes the dashboard, unless that shows the same already.

| File | Purpose |
| ---- | ------- |
| `status.py` | Does all of this. |
| `records.py` | Reads the results of a run, and refuses what does not have the expected form. |
| `data.py` | Reads and writes the branch with the data, and describes its files. |
| `problems.py` | Finds out which problems are open. The reports of the tests use it too. |
| `overview.py` | Sums up all runs in the title, labels and text of an issue. |
| `dashboard.py`, `dashboard.css` | Show all pull requests on web pages. |
| `issue.py` | Finds or creates the issue, and adds comments. All of these workflows use it. |
| `start_timer.py` | Makes sure that a run of the timer waits. |
| `markup.py`, `github.py` | Make foreign text harmless, and talk to GitHub. |

## Rules

- **Problems:** a problem of the tests is open until all tests that show it pass, wherever they
  failed because of the pull request. Those of the compatibility check are what its newest run
  has proven.
- **Order:** results for the newest commit count most, then those of the tests that started last.
  A slow run for an old commit can finish after one for a newer commit.
- **Agents that stop early,** or whose text is held back: their scripts are not saved. So their
  passes prove nothing, and nobody can repeat their failures. These are problems until another
  agent has finished. If that did not run the same test, a person has to judge them. Until then,
  the result is "not finished" at best, also after a repeat.
- **Names:** a new test that has the name of a different one gets another name, such as `name-2`.
- **Result:** problems count first. Then come "not finished", "needs a review" and "nothing new
  found". For the last one, every saved test needs a result for the newest commit. Tests that
  fail with the published packages too are listed as old bugs, and do not change the result.
- **Runs without a result:** the text names those of the last seven days, as long as no newer run
  has replaced them. They change nothing else. If somebody canceled one, it is left out.
- **Outdated:** the newest run of a workflow is about another commit than the newest one of the
  pull request. The compatibility check does not repeat by itself.
- **Repeats:** the tests repeat until the newest version of each of them has a result for the
  newest commit. It does not matter which run delivers that. So they also repeat if an agent adds
  or corrects a test while it is busy with an older commit. After two runs that knew all tests
  and left one without a result, nothing repeats anymore. There is at least an hour between them,
  because an outage can last. If somebody cancels a repeat, that is final for this commit. All of
  this also applies to repeats that somebody has started by hand.
- **Trust:** new commits only get tested by themselves if everybody who can push to the branch
  is trusted. So the branch has to be in the repository that the pull request targets, or in one
  of its author, who is the owner of this repository or named in the variable `TRUSTED_AUTHORS`.
  For all others, the issue asks a person to look at the changes and to start the tests by hand.
- **Other people:** an issue only shows up on the pull requests of the owner of this repository.
  Nothing else may mention anybody or leave a trace elsewhere. GitHub's own renderer checks
  each text before it is published.
- **Issues belong to this workflow.** It overwrites other changes to the title and the text, but
  keeps other labels.

## Operating the workflow

- The issues have the label `pr-status`, one of `problems`, `unclear` and `passed`, and
  `outdated` or `running` if that applies.
- To turn off the timer, delete the environment `pull-request-status-timer` in the settings of the
  repository. To turn it on again, create the environment with a wait timer of 30 minutes, there or
  with this command:
  `gh api --method PUT repos/christopherco/CBL-Mariner/environments/pull-request-status-timer -F wait_timer=30`.
  With less than 10 minutes, the timer stays off. Otherwise, the two workflows would start each
  other all the time.
- To have the pull requests of more people tested by themselves, name all of them:
  `gh variable set TRUSTED_AUTHORS --body '<login> <login>'`. This replaces the earlier list.
- Only runs from the default branch count. To add others, start the workflow with their numbers:
  `gh workflow run pull-request-status.yml -f runs='<run> <run>'`.
- To test a change, push it to another branch and add `--ref <branch>` to the command above. Then
  the data goes to the branch `pull-request-data-trial`, and only issues with the title
  "Trial: ..." change. The other two workflows create these when they run from another branch.
- To correct a result, edit the files in `runs/` on the branch `pull-request-data`. The next call
  updates the issue.

## Dashboard

The first page lists all pull requests, and starts with those that need attention and merged
ones with open problems. Each pull request has a page with its problems, and with the results
of every test in all runs side by side. All of that comes from the same `Overview` as the issue,
so the two never contradict each other.

- **To turn it on,** choose "GitHub Actions" as the source in the settings of the repository
  under "Pages". The next call publishes it at `https://<owner>.github.io/<repository>/`, and
  adds a link to each issue. Everybody can see it, like the issues.
- **Without GitHub Pages,** only calls that somebody starts by hand write the pages. They are in
  the artifact `dashboard`.
- **To look at a change,** write the pages from the current data, and open `index.html` in them:

  ```bash
  export GITHUB_REPOSITORY=christopherco/CBL-Mariner
  python3 scripts/ci/components/pull-request-status/dashboard.py pull-request-data pages
  ```

- **Foreign text** gets escaped, unless code marks it as `Html`. The pages also have no scripts,
  and forbid the browser to run or load anything.

## What other tools can rely on

The dashboard Coast Guard reads the issues. So talk to its team before you change one of these
parts. Everything else is for people and can change, also the title.

- **Author:** only issues by `github-actions[bot]` count.
- **First line of the text:** `<!-- pull-request-status microsoft/azurelinux 21386 -->`, with the
  repository and the number of the pull request.
- **Labels:** exactly one of `problems`, `unclear` and `passed`, for everything together. Also
  `outdated` if a result is about an older commit, and `running`.
- **State:** open as long as the pull request is open. So closed does not mean that nothing is
  wrong.
- **First table:** one row starts with `| Package tests |` and one with `| Compatibility |`. Then
  come the result, the commit with a link that has the full SHA, the time and links. The result
  is an icon and the workflow's own words, or only `not run`.

## Tests

```bash
python3 -m pip install -r scripts/ci/components/pull-request-status/tests/requirements.txt
python3 -m pytest scripts/ci/components/pull-request-status/tests
```
