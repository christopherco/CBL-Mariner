# Azure Linux 4.0 kernel update pilot

The workflow is defined in `christopherco/CBL-Mariner` on the
`christopherco/4.0/kernel-update-pilot` branch. It runs once a day, and can be
started by hand:

```bash
gh workflow run kernel-update-pilot.lock.yml -R christopherco/CBL-Mariner \
  --ref christopherco/4.0/kernel-update-pilot
```

## When it builds

The first job is read-only. It takes the newest `rolling-lts/azl4` tag of the
series in `scripts/ci/kernel/update/update.toml`. The run ends there, with the
reason in its summary, when:

- `microsoft/azurelinux` `4.0` already has that version; or
- an open pull request against `4.0`, in the fork or upstream, already pins
  exactly that version. The job reads `base/comps/kernel/kernel.comp.toml` at the
  head of every open pull request. Titles do not matter, and neither do pull
  requests for other versions.

The daily run also skips a version whose pull request in the fork was closed
without merging, or whose [notice](#when-it-gets-stuck) waits for a person. A run
started by hand builds it again. If that run gets stuck, the daily run follows
its notice and no longer looks at the pull request that was closed before.

To build the newest version although an open pull request already has it, add
`-f ignore_open_prs=true` to the command above. The daily run never does this. If
a run with this option gets stuck, the next daily run closes its notice again,
unless the other pull request was closed meanwhile.

The schedule is 06:23 UTC, which is 22:23 PST or 23:23 PDT. GitHub usually starts
this fork's scheduled runs four to seven hours late. It runs schedules only from
the default branch, so the pilot branch has to stay the fork's default branch.

## What it builds

The sync job resolves `microsoft/azurelinux:4.0` once. It creates the fork's
`4.0` branch at that commit when missing, or fast-forwards it when the current
fork SHA is an ancestor. Candidate preparation and validation then use the exact
captured upstream commit.

The workflow branch supplies the pilot-only
`scripts/ci/kernel/update` helpers through a sparse checkout under
`base/build/work/kernel-update-tools`. They are mounted or invoked read-only
and remain outside the candidate tree and generated patch; the package baseline
is always the captured upstream commit.

The workflow prepares one paired update and builds `kernel-headers` and an
initial `kernel` candidate directly with `azldev` on native x86_64 and Arm64
runners.

Each architecture runs its own initial build, plan and permutation builds, so
neither waits for the other. An architecture whose initial build passes plans
nothing. For a recognized Kconfig failure, the plan resolves immutable upstream
evidence and covers the complete deduplicated Cartesian product of generated and
verified preserving alternatives. Each architecture may plan at most eight
permutations and builds at most four at once; a larger product fails planning
and is never truncated. Exact `make listnewconfig` assignment lines under the
architecture-specific recommendation wrapper are added as fixed edits to every
alternative only after verifying the symbol is new and the target declaration
introduced that direct default; duplicate or unknown lines fail planning.

The finalizer waits for both architectures, combines their plans, and requires a
complete result for every planned permutation. It selects one passing
generated-value configuration when possible. If every kernel of an architecture
failed to build or to [boot](#boot-tests), it preserves a concrete deterministic
candidate in a **Blocked** draft. If planning is refused or a job breaks on one
architecture, the other still finishes and uploads its results, but no draft is
published.

The workflow opens a draft in `christopherco/CBL-Mariner` against its
synchronized `4.0`; it never publishes RPMs.

Review the source pin and checksum, the two header outcomes, the two initial
kernel outcomes, every permutation's exact Kconfig changes and causal commits,
every boot result, and the selected result for each architecture.

## Boot tests

Each job that builds a kernel then boots that kernel in QEMU, on the same runner.
It installs the built RPMs into a small Azure Linux 4.0 root filesystem, makes an
initramfs, and starts the kernel through UEFI. QEMU uses KVM where the runner has
it, and emulates the CPU otherwise.

The kernel booted if systemd reached its default target, `uname -r` matches the
built package, a module from the built packages loads, and the machine powers off
cleanly. A driver that a Kconfig repair turned into a module has to load too, but
it does not have to find hardware. The result says so if no module was found for
such a driver.

| Outcome | Meaning | Effect |
| --- | --- | --- |
| Booted | All of the above. | The build counts as passed. |
| Failed to boot | A panic, a hang, emergency mode or a failed check, although a released Azure Linux kernel boots in the same virtual machine. | The build does not count as passed. It never leads to a Kconfig plan. |
| Not tested | The test itself did not run, or a released kernel does not boot in it either. | The selection stays the same, but the draft gets a **Needs maintainer review** flag. |

A boot that takes longer than 10 minutes with KVM, or 20 minutes with an emulated
CPU, counts as a hang. The console log is kept for seven days as `boot-console.log`
in the artifact of the build, `kernel-probe-*` or `kernel-permutation-result-*`, or
in `kernel-boot-test-*` if only the boot test ran.

These tests use QEMU only. They do not cover Azure hardware, Hyper-V or secure
boot.

To check the boot test itself on both runner types, start a run that boots the
published Azure Linux 4.0 kernel. It builds nothing and opens no pull request:

```bash
gh workflow run kernel-update-pilot.lock.yml -R christopherco/CBL-Mariner \
  --ref christopherco/4.0/kernel-update-pilot -f test_boot=true
```

## When it gets stuck

If a version had to be built and the run ends without a pull request, the
workflow opens an issue in the fork. A **Blocked** draft is a pull request, so it
needs no issue. The issue mentions and is assigned to the `notice.owner` in
`update.toml`. It says what stopped, quotes the log, lists what was fine and gives
the next step.

Each version has one issue. Later runs update it instead of opening another one,
and close it when a pull request for that version is open, when upstream has the
version, or when a newer version replaces it.

| What stopped | What the daily run does | What you do |
| --- | --- | --- |
| The fork sync | Tries again. It notifies you again only if the fork needs another sync. | [Sync the fork](#sync-the-fork). Nothing else is needed. |
| Any later job | Waits, because a new try costs hours of builds. | Follow the issue, then start a run or close the issue. |

A newer tag is always built, whatever happened to the one before it. If the first
job itself fails, no version is known, so the failed run is the only sign.

To check that the notifications arrive, send a test notice. It opens an issue
marked as a test and builds nothing:

```bash
gh workflow run kernel-update-pilot.lock.yml -R christopherco/CBL-Mariner \
  --ref christopherco/4.0/kernel-update-pilot -f test_notice=true
```

## Sync the fork

The sync job pushes with the workflow's own `github.token`. GitHub does not let
that token change files under `.github/workflows`, so an upstream change to one of
them needs a person. Open the fork's
[`4.0` branch](https://github.com/christopherco/CBL-Mariner/tree/4.0), select
**Sync fork**, then **Update branch**. The GitHub CLI can do the same with a token
that has the `workflow` scope (`gh auth refresh -s workflow`):

```bash
gh repo sync christopherco/CBL-Mariner -b 4.0
```

The optional secret `GH_AW_GITHUB_TOKEN`, a PAT with **Contents: write** and
**Workflows: write**, would remove this step. The pilot does not use it.

The workflow never force-pushes or rewrites the fork base. If fork `4.0` has
commits that upstream does not have, the sync job fails until a person moves them
to another branch and overwrites `4.0` by adding `--force` to the command above.

## Permissions

Safe-output uses the workflow-scoped `GITHUB_TOKEN` with **Contents: write** and
**Pull requests: write** to create the `automation/4.0/kernel-update-*` branch and
draft. Repository or organization policy must permit those pushes and PR
creation, including the repository setting that allows GitHub Actions to
create and approve pull requests. `GH_AW_CI_TRIGGER_TOKEN` remains optional
and is used only to trigger follow-up PR CI; it is not used for upstream reads,
fork sync, branch pushes, or PR creation. Only the job that posts notices has
**Issues: write**.

Edit [the workflow source](../.github/workflows/kernel-update-pilot.md) and run
`gh aw compile kernel-update-pilot` to regenerate the workflow lock.
