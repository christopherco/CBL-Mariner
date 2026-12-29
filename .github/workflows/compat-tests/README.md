# Tests of the compatibility check

The workflow [`compat-tests.yml`](../compat-tests.yml) tests a commit of
"Check Compatibility" on published packages, so nobody needs their own computer for that. It
builds nothing, runs no agent and writes nothing to the repository.

## Starting it

```bash
gh workflow run compat-tests.yml --ref chrco-microsoft-compat-check-github-tests \
  -f commit=<commit> -f parts=replays -f sources="bind-9.18.50-6 varnish-7.7.3-6"
```

| Input | Meaning |
| ----- | ------- |
| `commit` | The commit or branch with the code to test. |
| `compare_with` | Another one. Only `headers` and `metadata` use it. |
| `parts` | Some of the parts below. The default is all except `libraries`. |
| `sources` | The updates for `replays` and `libraries`, with version and release. Without any, `replays` takes four with known results, and `libraries` takes all 374 of its list. |

| Part | What it does |
| ---- | ------------ |
| `replays` | Compares published updates with what was there before, with all checks, on both architectures. |
| `headers` | Runs the header check on all published version updates, and lists what differs between the two commits. |
| `unit` | Runs all unit tests on both architectures. |
| `metadata` | Does the same as `headers` for the metadata check. |
| `libraries` | Compares 374 updates on x86_64 without installing them, and their libraries with plain abidiff as a second opinion. Takes hours. |
| `question:NAME` | Runs `questions/NAME.py` over the published headers or metadata, and shows its answer. |

A new question only needs a script in `questions/`. It names the data that it needs in a line
such as `DATA: headers`, reads that from `/data`, as `collect.py` describes it, and has the code to
test in `/code`. It writes JSON with `numbers`, `hits` and `problems` to the file in its first argument. If
there are problems, the run is red. Because the answer is often 0, each script first tries
examples that have to lead to a hit.

## Reading the result

The summary is on the page of the run, and in the artifact `summary` as `summary.json`. The
artifact `reports` has the complete report of each replay, and the artifacts `task-*` have
the logs and raw results.

The run is only green if everything finished and all unit tests passed. The result of a
replay and differences between two commits do not change the color, because only a person knows
what they should be. If a check of a replay did not finish, the run is red, even if
the replay is a FAIL anyway. The only exception is a library without debug information, such
as that of varnish: no other run could check it either. The summary lists it under
`cannot_be_checked`, and without a FAIL, the replay is INCONCLUSIVE.

The headers and the metadata of all updates are in the artifacts `compat-data-*`. Later runs use
them and only download what was published since then. `collect.py` does that with
the code of a fixed commit, so the data does not depend on the commit to test. Increase the
version in `plan.py` if its form changes.
