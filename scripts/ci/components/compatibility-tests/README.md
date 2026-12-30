# Tests of the compatibility check

Helpers for the workflow [`compat-tests.yml`](../../../../.github/workflows/compat-tests.yml). It
tests the code in [`compatibility/`](../compatibility/README.md) on packages that are
published, so nobody needs their own computer for that. It builds no package, runs no agent and has a
token that can only read.

## Using it

Choose Actions, "Compatibility tests", "Run workflow", or start it from the command line:

```bash
gh workflow run compat-tests.yml -f commit=<branch> -f parts="replays unit"
gh workflow run compat-tests.yml -f commit=<branch> -f compare_with=<other branch> -f parts="headers metadata"
gh workflow run compat-tests.yml -f commit=<branch> -f parts=replays -f sources="libpng-1.6.59-7 cjson-1.7.19-2"
```

| Input | Meaning |
| ----- | ------- |
| `commit` | The commit or branch with the code to test. Without one, it is the branch that the run starts from. |
| `compare_with` | Another one. Only `headers` and `metadata` use it. |
| `parts` | Some of the parts below. The default is `replays headers unit metadata`. |
| `sources` | Updates for `replays` and `libraries`, with version and release, instead of their own lists. |

| Part | What it does |
| ---- | ------------ |
| `replays` | Compares published updates with what was there before, with all checks, on both architectures. The usual ones must have the results in `plan.py`. With `sources`, nothing is expected. |
| `headers` | Runs the header check on all published version updates, and lists what differs between the two commits. |
| `unit` | Runs all unit tests on both architectures. |
| `metadata` | Does the same as `headers` for the metadata check. |
| `libraries` | Compares the 374 updates in `libraries.txt` on x86_64 without installing them, and their libraries with plain abidiff as a second opinion. Takes hours. |
| `question:NAME` | Runs `image/questions/NAME.py` over the published headers or metadata, and shows its answer. |

## Reading the result

The summary is on the page of the run, and in the artifact `summary` as `summary.json`. The
artifact `reports` has the complete report of each replay, and the artifacts `task-*` have
the logs and raw results.

A run is red if something did not finish, if a unit test failed, or if one of the usual replays has
another result than expected. The run says which one. The results in `plan.py` belong to the
version of the check on the same branch. So if you test a commit with other rules, some can differ on
purpose, and a commit that changes a rule also changes them. Differences between two commits do not
make a run red, because only a person knows what they should be.

If a library has no debug information, such as that of varnish, no other run could check
it either. The summary lists it under `cannot_be_checked`, and that alone does not make the run red.
But without a FAIL, the result of that replay is INCONCLUSIVE.

## How it works

1. `plan.py` checks the inputs and splits the parts into jobs, of which at most seven run at once.
2. `run.py` does the work of a job. Everything from packages runs in the image that
   the code to test builds, and nothing there has a token.
3. `summary.py` combines the results. What is planned but has no result did not finish.

The headers and the metadata of all version updates are in the artifacts `compat-data-*`. Any run finds
them, no matter from which branch, and only downloads what was published since then. GitHub deletes
artifacts after 90 days, so a run stores data again that is older than 30 days. If it is gone, the next
run collects everything again, which takes about 15 minutes. Increase the version in `plan.py` if the
form of the data changes.

A new question only needs a script in `image/questions/`. It names the data that it needs in a line
such as `DATA: headers`, reads that from `/data`, as `collect.py` describes it, and has the code to
test in `/code`. It writes JSON with `numbers`, `hits` and `problems` to the file in its first
argument. Because the answer is often 0, a script first has to find something in made-up examples.

| File | Purpose |
| ---- | ------- |
| `plan.py` | Checks the inputs, plans the jobs, and has the usual replays with their results. |
| `run.py` | Runs one job. |
| `summary.py` | Writes the summary and the reports. |
| `libraries.txt` | The updates for the part `libraries`, one job in each line. |
| `image/collect.py` | Collects the headers or the metadata of all version updates. |
| `image/examine.py` | Runs the header check or the metadata check of one commit on them. |
| `image/second_opinion.py` | Does the work of the part `libraries`. |
| `image/questions/` | Scripts that answer questions about all version updates. |

What is in `image/` needs the tools of Azure Linux, so it only runs in the image.

## Tests

```bash
python3 -m pip install -r scripts/ci/components/compatibility-tests/tests/requirements.txt
python3 -m pytest scripts/ci/components/compatibility-tests/tests
```
