# Pull request status

Helpers for the workflow
[`pull-request-status.yml`](../../../../.github/workflows/pull-request-status.yml). It keeps one
issue in this repository for each pull request that was tested or checked here. The title
has the result, for example "❌ 4 problems: PR 21386 build(libarchive): bump release for
rebuild". The text has the state of all runs, the open problems and links to the logs, and
the reports are comments.

Three workflows deliver results:

| Workflow | What it does |
| -------- | ------------ |
| [Test Upstream Pull Request](../pull-request-tests/README.md) | An agent chooses tests and runs them in VMs. |
| Repeat Pull Request Tests | Repeats these tests for a new commit, without AI. |
| Check Compatibility | Compares the interfaces of the packages with the published ones. |

Pull Request Status runs whenever one of them starts or ends, every 30 minutes, and by hand.
Each call handles everything that is new:

1. It adds the results of finished runs to the branch `pull-request-data`.
2. It looks up the state and the newest commit of each pull request.
3. If an open pull request has a new commit, it starts Repeat Pull Request Tests, once that
   workflow exists.
4. It updates the issues that have changed, and closes those of closed pull requests.

| File | Purpose |
| ---- | ------- |
| `status.py` | Does all of this. |
| `records.py` | Reads the results of a run, and refuses what does not have the expected form. |
| `data.py` | Reads and writes the branch with the data, and describes its files. |
| `problems.py` | Finds out which problems are open. The reports of the tests use it too. |
| `overview.py` | Sums up all runs in the title, labels and text of an issue. |
| `issue.py` | Finds or creates the issue, and adds comments. All of these workflows use it. |
| `markup.py`, `github.py` | Make foreign text harmless, and talk to GitHub. |

## Rules

- **Problems:** a problem of the tests is open until all tests that show it pass. Those of the
  compatibility check are what its newest run has proven.
- **Order:** results for the newest commit count most, then those of the tests that started last.
  A slow run for an old commit can finish after one for a newer commit.
- **Agents that stop early,** or whose text is held back: their scripts are not saved. So their
  passes prove nothing, and nobody can repeat their failures. These are problems until another
  agent has finished. If that did not run the same test, a person has to judge them.
- **Names:** a new test that has the name of a different one gets another name, such as `name-2`.
- **Result:** problems count first. Then come "not finished", "needs a review" and "nothing new
  found". Tests that fail with the published packages too are listed as old bugs, and do not
  change the result.
- **Runs without a result:** the text names those of the last seven days, as long as no newer run
  has replaced them. They change nothing else. If somebody canceled one, it is left out.
- **Outdated:** the newest run of a workflow is about another commit than the newest one of the
  pull request. The compatibility check does not repeat by itself.
- **Repeats:** each new commit is tested once, with a second attempt an hour later if that ends
  without a result. If somebody cancels the run, that is final. If an agent adds tests for an
  older commit in the meantime, they are repeated once more.
- **Other people:** an issue only shows up on the pull requests of the owner of this repository.
  Nothing else may mention anybody or leave a trace elsewhere. GitHub's own renderer checks
  each text before it is published.
- **Issues belong to this workflow.** It overwrites other changes to the title and the text, but
  keeps other labels.

## Operating the workflow

- The issues have the label `pr-status`, one of `problems`, `unclear` and `passed`, and
  `outdated` or `running` if that applies.
- Only runs from the default branch count. To add others, start the workflow with their numbers:
  `gh workflow run pull-request-status.yml -f runs='<run> <run>'`.
- To test a change, push it to another branch and add `--ref <branch>` to the command above. Then
  the data goes to the branch `pull-request-data-trial`, and only issues with the title
  "Trial: ..." change. The other two workflows create these when they run from another branch.
- To correct a result, edit the files in `runs/` on the branch `pull-request-data`. The next call
  updates the issue.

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
