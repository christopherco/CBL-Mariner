# Azure Linux 4.0 kernel update pilot

The manual workflow is defined and dispatched from
`christopherco/CBL-Mariner` on the
`christopherco/4.0/kernel-update-pilot` branch. The first job resolves
`microsoft/azurelinux:4.0` once. It creates the fork's `4.0` branch at that
commit when missing, or fast-forwards it when the current fork SHA is an
ancestor. Candidate preparation and validation then use the exact captured
upstream commit.

The workflow branch supplies the pilot-only
`scripts/ci/kernel/update` helpers through a sparse checkout under
`base/build/work/kernel-update-tools`. They are mounted or invoked read-only
and remain outside the candidate tree and generated patch; the package baseline
is always the captured upstream commit. Run:

```bash
gh workflow run kernel-update-pilot.lock.yml -R christopherco/CBL-Mariner \
  --ref christopherco/4.0/kernel-update-pilot
```

If a newer eligible tag exists, the workflow prepares one paired update and
builds `kernel-headers` and an initial `kernel` candidate directly with
`azldev` on native x86_64 and Arm64 runners.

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
generated-value configuration when possible; if every permutation for an
architecture fails, it preserves a concrete deterministic candidate in a
**Blocked** draft. If planning is refused or a job breaks on one architecture,
the other still finishes and uploads its results, but no draft is published.

The workflow opens a draft in `christopherco/CBL-Mariner` against its
synchronized `4.0`; it never publishes RPMs or boot-tests them. No eligible tag
means no builds or draft.

Review the source pin and checksum, the two header outcomes, the two initial
kernel outcomes, every permutation's exact Kconfig changes and causal commits,
and the selected result for each architecture.

The workflow deliberately never force-pushes or rewrites the fork base. If fork
`4.0` is ahead of or diverged from the captured upstream commit, the sync job
fails and requests manual reconciliation. To synchronize manually without a
force update, check out `4.0`, merge the upstream branch with
`git merge --ff-only`, and push the normal fast-forward:

```bash
git fetch https://github.com/microsoft/azurelinux.git 4.0
git checkout 4.0
git merge --ff-only FETCH_HEAD
git push origin 4.0
```

Fork synchronization uses `GH_AW_GITHUB_TOKEN` when configured and falls back
to the workflow-scoped `github.token`. Configure `GH_AW_GITHUB_TOKEN` as a PAT
with **Contents: write** and **Workflows: write** when the upstream `4.0` delta
can add or change files under `.github/workflows`; `github.token` cannot push
those workflow-file changes. The fallback remains valid when the branches are
already equal or the sync does not modify workflow files. Safe-output keeps
using the workflow-scoped `GITHUB_TOKEN` with **Contents: write** and **Pull
requests: write** to create the `automation/4.0/kernel-update-*` branch and
draft. Repository or organization policy must permit those pushes and PR
creation, including the repository setting that allows GitHub Actions to
create and approve pull requests. `GH_AW_CI_TRIGGER_TOKEN` remains optional
and is used only to trigger follow-up PR CI; it is not used for upstream reads,
fork sync, branch pushes, or PR creation.

Edit [the workflow source](../.github/workflows/kernel-update-pilot.md) and run
`gh aw compile kernel-update-pilot` to regenerate the workflow lock.
