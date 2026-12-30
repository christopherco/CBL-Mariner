# Compatibility check

Helpers for the agentic workflow
[`check-compatibility.md`](../../../../.github/workflows/check-compatibility.md). It builds
Azure Linux 4.0 without and with a pull request (PR), compares both with the packages that
customers can already install, and reports what the PR would break.

## Using it

Choose Actions, "Check Compatibility", "Run workflow", and enter the number of a PR in
`microsoft/azurelinux` or a link to a PR there or in this fork. The PR has to be for `4.0`,
can be open, closed or merged, and can change up to five components, but not the kernel.
Without the option `explain`, no AI runs, and the report says how to get an explanation later.

The report is a comment on the issue about the PR. All workflows that test or check a PR share
that issue, and [Pull Request Status](../pull-request-status/README.md) keeps its title, text and
state up to date. A later run adds a new report and hides the older ones of this check.

| Result | Meaning | Run |
| ------ | ------- | --- |
| PASS | Nothing found | Green |
| REVIEW | A person has to judge a change | Green |
| FAIL | Proven incompatibility | Red |
| INCONCLUSIVE | The check could not finish | Red |

If the report cannot be published, the run is red too, and says why.

A script decides the result. If there are findings, an agent explains them in a comment
below the report. It cannot change the result, and without it the report is still complete.
If the check could not finish, a script says so at the top of the comment.

A PR that changes no package ends green right away. That includes one that only changes the
publish channels: its effect comes with the next build of these packages, and this check
does not see it.

If a PR changes files of a package in `base/comps/`, but neither its spec in `specs/` nor its
lock file, the author probably forgot `azldev comp update` and `azldev comp render`. The report
or, without one, the run says so. This does not change the result, because the builds in
production only go by these two as well.

## How it works

1. `prepare` finds the two commits and the components that differ between them. For a merged
   PR, "without" is the newest commit on `4.0` that does not belong to it. Otherwise it is
   the tip of `4.0`, and "with" is the PR merged into that. It looks for changes with the
   version of azldev that `4.0` names, because the PR could name one that sees none. azldev
   only compares the lock files, and they can be out of date. So if the PR changes the specs
   of a package in which azldev sees no change, the check stops and says so.
2. `build` builds these components on both sides, natively on x86_64 and aarch64. Those that
   need each other are built with each other's new packages.
3. `compare` runs all checks on each architecture. The PR is judged against what customers
   have: the highest published version of each package, whatever component it is from. For a
   merged PR, that is what existed when it was merged. A difference that 4.0 has without the PR
   too is reported, but does not count.
4. `issue` finds the issue about the PR or creates it, and `report` combines both architectures,
   decides, and publishes the report there.
5. The agent explains the findings, and `explain_finding` publishes that.
6. Without `explain`, `notify` tells Pull Request Status that the run is done, because GitHub does
   not do that for runs that were started by another workflow.

A break in a public library counts even if no Azure Linux package uses the broken part. A
library is public if other software can link to it, or already does:

- a `-devel` package of the component has a link or a linker script for it,
- a pkg-config file of the component names it, also in a directory of its own,
- it is in a package that also has headers in `/usr/include`, or
- a package of another component needs it. If the component has several with that name, only those
  count that the loader or the linker finds, if there are any. glibc, for example, also has a copy
  of `libc.so.6` for cross compilers, which no program loads.

Haskell libraries are left out, because they have no debug information.

Two components can have a package with the same name. If the new one has the higher version, it
is compared with the one that customers have so far, like any update. If not, nobody gets it.
That is normal for some gems in `ruby`, but it is a FAIL if it applies to a whole component.
If a new package obsoletes one of another component, dnf replaces that one. This needs a review,
but the old package does not count as broken as well.

Other teams publish in the repositories `cloud-native` and `microsoft`, which customers have
switched on by default. What is there belongs to other components, even if its source has the
same name, and no PR for 4.0 removes it. So far, only `containernetworking-plugins` is in Base too.
If the new package is not higher than the one from there, this only needs a review: nothing
breaks, and those who have switched that repository off still get the new one. The comparison is
about them then. It only leaves out that one package, and not all others in the repository.

If a Rust crate drops an optional feature, the package for it disappears, such as
`rust-cssparser+dummy_match_byte-devel`. That is only listed as long as the package of the crate
itself stays: customers do not install these, and what needs one to build is found by another
check. The updates with dnf leave these packages out, because they need exactly the old version of
their crate, and dnf would hold that back.

Not everything that a public library exports is public:

- Many libraries export internal functions by accident. If no public header mentions one or the
  class that it belongs to, no other package uses it and it has no version, a break in it only
  needs a review. The same applies to a variable such as `_PyRuntime` of Python, with an
  underscore in front, if nothing public in the headers uses it. It does not apply to such
  functions, because many modules of Python use some. In doubt, it stays a FAIL: if the headers
  can build the name out of parts or give a part of it to a macro of another package, if such a
  macro is in the class, as `Q_OBJECT` of Qt often is, if a static library of the component
  needs the symbol, or if the name is from Fortran.
- A package uses a symbol if it imports it, or if one of its programs has a copy of a variable.
  Modules and plugins often use a library without being linked to it. So for symbols without a
  version, packages that need the component for another reason count too, and the report names
  them separately.
- If the version of a symbol has PRIVATE or INTERNAL in its name, a break is only listed,
  unless a package of another component imports the symbol. gdal, for example, uses one of the
  private functions of json-c.
- If only old versions of symbols changed, the report says that programs which were built with
  the published package do not use them. A lost one is a FAIL nevertheless. A changed type only
  needs a review, unless a published package still uses such a version. libkcapi, for example,
  keeps a version of `kcapi_md_sha256` for programs that are older than that.
- If symbols get a version for the first time, as in wasmedge, programs still find them. But
  libabigail takes them for others and compares nothing. So it gets a description of both
  libraries without these versions. It does the same with a version that is no longer the default,
  for example if glibc gets a new version of a function and keeps the old one for existing
  programs. Then both descriptions say that it is not the default.

Headers are compared by their words, because no tool can see in a library that a macro or an
inline function changed. What counts is what programs get:

- Each definition is compared with the header at the same place. If its name is not there any
  more, it may be in another header of the package.
- Names with an underscore in front are private, unless something public uses them. Macros such
  as `_XOPEN_VERSION`, with one underscore and a capital letter, are public.
- What is behind `#if 0` or only for Windows is not public. What a program can switch on is.
- Something that is still there, but behind a condition that is false by default, counts as
  changed. So does something that only C or only C++ programs still see, and something with a
  new variant in front of it, if existing programs get that: by default, in C++, with a newer C
  standard, or with a switch that they could set before. A macro that the new header derives
  from one of these counts like it.
- A type may get new members if they do not change its size, its virtual functions, or how its
  objects are created and copied. An enum may get new values if all old ones keep theirs, and if
  it certainly does not need more than 32 bits because of them.
- Functions and variables that a library exports are left to libabigail, unless it does not
  know their types. If a function loses its `extern "C"`, that counts in any case: the library
  stays the same, but C++ programs look for another symbol from then on.

Files that others rely on need a review if they disappear, such as programs, services and
configuration. So does a link in such a place if it now leads in a circle, or to somewhere in
`/usr` where no package has anything. Other places, such as `/etc/alternatives`, can be created
on the system.

What 4.0 already has without the PR is found one symbol, type, definition, file, requirement
and scriptlet at a time. So the PR is only blamed for what it changes itself, or changes once
more. `tests/test_before.py` tries that for each check with all pairs of some changes.

If something breaks off, its checks count as unfinished, and the report says so. What is
already proven stays in the report. Only `report` decides about the color of the run, so a
missing explanation does not make it red. It only stays away if `prepare` says that there is
nothing to report, so a run is never green just because something got lost. If the server with
the packages does not answer, or sends a broken file, everything that needs it waits for up to
ten minutes and tries again, three times at most.

Nothing from the PR runs outside of containers, and no job that builds or installs it has
more than a token to read this public repository. The jobs that write to the issue run
nothing from the PR and show all of its texts as code.

GitHub's runner obeys commands in the output of a step, such as `##[add-mask]...` in the name
of a file. One of them could suppress the outputs of a job. So every step that can print text
from the PR starts with
[`stop-commands.sh`](../pull-request-tests/stop-commands.sh), which turns them off. They stay
off until the next step, also our own, so what belongs on the page of the run comes from a
step after that. `tests/test_runner.py` runs all these steps with programs that print such
commands. Actions print too, so `build.py` refuses packages whose names could be one.

| File | Purpose |
| ---- | ------- |
| `rules.py` | **Every rule**: how serious each kind of difference is, and what the report says about it. |
| `pull_request.py` | Reads the input, finds the commits and the changed components. |
| `build.py` | Builds the components of one side, again if one needed another's new package. |
| `container.sh`, `Dockerfile` | Run the comparison in containers without credentials. |
| `compare.py`, `inputs.py` | Collect the packages, run the checks, and set apart what 4.0 already has. |
| `selftest.py` | Compares sample libraries with known answers before each comparison. |
| `libraries.py`, `elf.py` | Shared libraries: names, symbols, and types with libabigail. |
| `internal.py` | Sets apart what a library exports, but programs cannot use. |
| `users.py` | Finds the published packages that use a changed library, function or header. |
| `headers.py`, `declarations.py`, `preprocessor.py` | C headers: macros, inline functions and declarations. |
| `metadata.py` | Names, versions, Provides, file lists and scriptlets. |
| `dependencies.py` | Asks libsolv, the solver behind dnf, what can still be installed and built. |
| `transactions.py` | Installs, updates, downgrades and removes the packages with dnf. |
| `repositories.py`, `rpms.py`, `packages.py` | Read the published repositories, also as of an earlier time, and packages. |
| `verdict.py`, `report.py`, `markup.py`, `problems.py` | Combine the architectures, decide, and write the report. |
| `publish.py`, `comments.py`, `explain.py`, `actions.py` | Publish the report and the agent's explanation as comments. |
| `replay.py` | Prepares the comparison of an update that is already published. |

## Trying a change

A replay needs Docker, but no build and no PR. It compares a published update with what was
published just before it. These three have to fail, because `bind-dyndb-ldap`, `emacs` and
`varnish-modules` still need the old version:

```bash
container=scripts/ci/components/compatibility/container.sh
bash "$container" build
for update in bind-9.18.50-6 tree-sitter-0.26.7-3 varnish-7.7.3-6; do
  bash "$container" replay "$update.azl4.src.rpm" "base/build/work/scratch/$update"
done
```

The results are in `result.json` and `transactions.json` in that directory. Another good
example is `python-alembic-1.20.0-2`: it conflicts with `python3-sqlalchemy1.4`, which it
worked together with before, so the check "Dependencies of other packages" asks for a review.

After editing the workflow, run `gh aw compile check-compatibility` and commit the lock file
with it. To run it from another branch, add `--ref <branch>` to
`gh workflow run check-compatibility.lock.yml -f pull_request=<number>`. To run it without an AI,
add `-f explain=false`. A run from another branch than the default one writes to an issue titled
"Trial: ...", so that no real one changes.

## Tests

```bash
bash scripts/ci/components/compatibility/container.sh test
```

Without Docker, this runs everything that does not need the tools of Azure Linux:

```bash
python3 -m pip install -r scripts/ci/components/compatibility/tests/requirements.txt
python3 -m pytest scripts/ci/components/compatibility/tests
```
