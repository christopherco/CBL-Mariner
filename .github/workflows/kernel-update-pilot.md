---
name: Azure Linux 4.0 Kernel Update
description: Update the fork's Azure Linux 4.0 kernel from upstream Azure Linux 4.0
intent: Produce one reviewable Azure Linux 4.0 pull request updating kernel and kernel-headers to the newest eligible upstream rolling-lts/azl4 tag.
on:
  schedule:
    # 22:23 PST or 23:23 PDT; GitHub often starts this fork's schedules hours late.
    # Keep it away from reenable-component-checks, which is due at 02:35 UTC.
    - cron: '23 6 * * *'
  workflow_dispatch:
    inputs:
      ignore_open_prs:
        description: Build the newest version even if an open pull request already has it.
        type: boolean
        default: false
      test_boot:
        description: Only boot the published Azure Linux 4.0 kernel on both runner types. Nothing is built.
        type: boolean
        default: false
      test_notice:
        description: Only send a test notice. Nothing is checked or built.
        type: boolean
        default: false
  roles: [admin, maintainer, write]
  needs: [check_update]
  reaction: none
  status-comment: false
if: needs.check_update.outputs.action == 'build'
concurrency:
  # The tests build nothing, so they do not wait for a running build.
  group: azl4-kernel-update-pilot${{ (inputs.test_boot || inputs.test_notice) && '-test' || '' }}
  cancel-in-progress: false
  # Keep every waiting run, so that the daily run never replaces one that a person started.
  queue: max
  job-discriminator: ${{ github.run_id }}
permissions:
  contents: read
  pull-requests: read
  copilot-requests: write
checkout:
  repository: christopherco/CBL-Mariner
  ref: '4.0'
  path: .
  current: true
  pull-request: false
  fetch-depth: 0
  github-token: ${{ secrets.GITHUB_TOKEN }}
model: claude-sonnet-5.6
engine: copilot
tools:
  github:
    mode: gh-proxy
    toolsets: [pull_requests]
network:
  allowed:
    - github
timeout-minutes: 45
jobs:
  # Read-only, and first: a run with nothing to do ends here, before the fork is
  # touched or a builder starts.
  check_update:
    if: github.repository == 'christopherco/CBL-Mariner' && github.ref == 'refs/heads/christopherco/4.0/kernel-update-pilot'
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    permissions:
      contents: read
      issues: read
      pull-requests: read
    outputs:
      action: ${{ steps.check.outputs.action }}
      version: ${{ steps.check.outputs.version }}
    steps:
      - &checkout_tooling
        name: Checkout kernel update tooling
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          sparse-checkout: |
            scripts/ci/kernel/update
          sparse-checkout-cone-mode: true
          persist-credentials: false
      - name: Check whether a kernel update is due
        id: check
        env:
          GH_TOKEN: ${{ github.token }}
          IGNORE_OPEN_PRS: ${{ inputs.ignore_open_prs }}
          TEST_BOOT: ${{ inputs.test_boot }}
          TEST_NOTICE: ${{ inputs.test_notice }}
        run: python3 scripts/ci/kernel/update/track-kernel-update.py check
  # Checks the boot test itself, for a run started with `test_boot`.
  test_boot:
    needs: [check_update]
    if: needs.check_update.outputs.action == 'test-boot'
    name: boot test (${{ matrix.arch }})
    runs-on: ${{ matrix.runner }}
    timeout-minutes: 60
    permissions:
      contents: read
    strategy:
      fail-fast: false
      matrix:
        include:
          - arch: x86_64
            runner: ubuntu-24.04
          - arch: aarch64
            runner: ubuntu-24.04-arm
    steps:
      - *checkout_tooling
      - name: Boot the published Azure Linux 4.0 kernel
        run: |
          set -euo pipefail
          mkdir rpms boot-result
          docker run --rm --volume "$PWD/rpms:/rpms" mcr.microsoft.com/azurelinux/core:4 \
            dnf --assumeyes download --destdir /rpms kernel-core kernel-modules-core kernel-modules \
            kernel-modules-extra kernel-modules-internal
          bash scripts/ci/kernel/update/boot-built-kernel.sh rpms boot-result
      - name: Keep the console log
        if: ${{ !cancelled() }}
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: kernel-boot-test-${{ github.run_attempt }}-${{ matrix.arch }}
          path: boot-result/
          if-no-files-found: error
          retention-days: 7
  sync_fork_base:
    needs: [activation]
    runs-on: ubuntu-24.04
    timeout-minutes: 20
    permissions:
      contents: write
    outputs:
      baseline_sha: ${{ steps.sync.outputs.baseline_sha }}
      fork_sha: ${{ steps.sync.outputs.fork_sha }}
      refusal: ${{ steps.sync.outputs.refusal }}
    steps:
      - name: Create or fast-forward the fork 4.0 base
        id: sync
        env:
          SYNC_TOKEN: ${{ secrets.GH_AW_GITHUB_TOKEN || github.token }}
        run: |
          set -euo pipefail
          upstream_url=https://github.com/microsoft/azurelinux.git
          fork_url=https://github.com/christopherco/CBL-Mariner.git
          read -r upstream_sha upstream_ref <<< "$(git ls-remote "$upstream_url" refs/heads/4.0)"
          if [[ ! "$upstream_sha" =~ ^[0-9a-f]{40}$ || "$upstream_ref" != refs/heads/4.0 ]]; then
            echo 'Unable to resolve microsoft/azurelinux:4.0 to exactly one commit.' >&2
            exit 1
          fi
          printf 'baseline_sha=%s\n' "$upstream_sha" >> "$GITHUB_OUTPUT"
          fork_ref="$(git ls-remote "$fork_url" refs/heads/4.0)"
          fork_sha=
          if [[ -n "$fork_ref" ]]; then
            read -r fork_sha fork_branch <<< "$fork_ref"
            if [[ ! "$fork_sha" =~ ^[0-9a-f]{40}$ || "$fork_branch" != refs/heads/4.0 ]]; then
              echo 'Unable to resolve christopherco/CBL-Mariner:4.0 to exactly one commit.' >&2
              exit 1
            fi
          fi
          printf 'fork_sha=%s\n' "${fork_sha:-missing}" >> "$GITHUB_OUTPUT"
          if [[ "$fork_sha" == "$upstream_sha" ]]; then
            echo 'Fork 4.0 already matches the captured upstream commit.'
            exit 0
          fi
          sync_repo="$RUNNER_TEMP/kernel-fork-sync.git"
          git init --bare --quiet "$sync_repo"
          git -C "$sync_repo" fetch --quiet --no-tags "$upstream_url" \
            "refs/heads/4.0:refs/heads/upstream-4.0"
          if [[ "$(git -C "$sync_repo" rev-parse upstream-4.0)" != "$upstream_sha" ]]; then
            echo 'microsoft/azurelinux:4.0 moved while its commit was being captured; rerun required.' >&2
            exit 1
          fi
          if [[ -n "$fork_sha" ]]; then
            if ! git -C "$sync_repo" cat-file -e "${fork_sha}^{commit}" 2>/dev/null ||
               ! git -C "$sync_repo" merge-base --is-ancestor "$fork_sha" "$upstream_sha"; then
              echo "Fork 4.0 ($fork_sha) is ahead of or diverged from upstream ($upstream_sha)." >&2
              echo 'Refusing to force-push or rewrite it; manually reconcile the branch, then rerun.' >&2
              echo 'refusal=diverged' >> "$GITHUB_OUTPUT"
              exit 1
            fi
            echo "Fast-forwarding fork 4.0 from $fork_sha to $upstream_sha."
          else
            echo "Creating fork 4.0 at $upstream_sha."
          fi
          auth="$(printf 'x-access-token:%s' "$SYNC_TOKEN" | base64 -w 0)"
          if ! pushed="$(git -C "$sync_repo" \
            -c "http.https://github.com/.extraheader=AUTHORIZATION: basic $auth" \
            push "$fork_url" "$upstream_sha:refs/heads/4.0" 2>&1)"; then
            printf '%s\n' "$pushed" >&2
            if grep -q 'refusing to allow .* workflow' <<< "$pushed"; then
              echo 'This token may not push upstream changes to workflow files; sync the fork by hand.' >&2
              echo 'refusal=workflow-files' >> "$GITHUB_OUTPUT"
            else
              echo 'Fork 4.0 changed concurrently or repository policy blocked the non-force push.' >&2
              echo 'No force or rewrite was attempted; resolve the branch or policy issue and rerun.' >&2
            fi
            exit 1
          fi
          unset auth
          printf '%s\n' "$pushed"
          read -r confirmed_sha confirmed_ref <<< "$(git ls-remote "$fork_url" refs/heads/4.0)"
          if [[ "$confirmed_sha" != "$upstream_sha" || "$confirmed_ref" != refs/heads/4.0 ]]; then
            echo 'Fork 4.0 did not verify at the captured upstream commit after push.' >&2
            exit 1
          fi
  prepare_candidate:
    needs: [check_update, activation, sync_fork_base]
    runs-on: ubuntu-24.04
    timeout-minutes: 30
    permissions:
      contents: read
    outputs:
      candidate_tree: ${{ steps.prepare.outputs.candidate_tree }}
      candidate_artifact: ${{ steps.share.outputs.artifact-id }}
      build_matrix: ${{ steps.prepare.outputs.build_matrix }}
      header_matrix: ${{ steps.prepare.outputs.header_matrix }}
      kernel_matrix_x86_64: ${{ steps.prepare.outputs.kernel_matrix_x86_64 }}
      kernel_matrix_aarch64: ${{ steps.prepare.outputs.kernel_matrix_aarch64 }}
      old_kernel_commit: ${{ steps.prepare.outputs.old_kernel_commit }}
      new_kernel_commit: ${{ steps.prepare.outputs.new_kernel_commit }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: microsoft/azurelinux
          ref: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          fetch-depth: 0
          persist-credentials: false
      - name: Checkout kernel update tooling
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: christopherco/CBL-Mariner
          ref: ${{ github.sha }}
          path: base/build/work/kernel-update-tools
          sparse-checkout: |
            scripts/ci/kernel/update
          sparse-checkout-cone-mode: true
          fetch-depth: 1
          persist-credentials: false
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: '3.12'
      - name: Validate baseline and prepare one candidate
        id: prepare
        env:
          BASELINE_SHA: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          TARGET_VERSION: ${{ needs.check_update.outputs.version }}
          IS_PR: 'false'
        run: |
          set -euo pipefail
          if [[ "$(git rev-parse HEAD)" != "$BASELINE_SHA" ]]; then
            echo 'Upstream checkout does not match the sync job baseline.' >&2
            exit 1
          fi
          docker build --build-arg "UID=$(id -u)" \
            --build-arg "AZLDEV_VERSION=$(cat .azldev-version)" \
            -t localhost/azldev-runner \
            -f .github/workflows/containers/azldev-runner.Dockerfile .github/workflows/containers/
          docker run --rm --cap-add=SYS_ADMIN --security-opt seccomp=unconfined \
            --security-opt apparmor=unconfined -v "$GITHUB_WORKSPACE:/workdir" \
            localhost/azldev-runner bash -euc '
              azldev comp list -q -O json -p kernel -p kernel-headers
              azldev comp render -p kernel -p kernel-headers
              git diff --exit-code -- specs/k/kernel specs/k/kernel-headers
            '
          (
            cd scripts/ci/kernel/kernel-config-checker
            python3 -m pip install --requirement=requirements.txt
            python3 -m pytest -q tests/test_kernel_config_validation.py --base-sha HEAD --head-sha HEAD
          )
          tools="$GITHUB_WORKSPACE/base/build/work/kernel-update-tools/scripts/ci/kernel/update"
          BASELINE_MATRIX="$(docker run --rm --cap-add=SYS_ADMIN --security-opt seccomp=unconfined \
            --security-opt apparmor=unconfined -v "$GITHUB_WORKSPACE:/workdir" \
            -v "$tools:/kernel-update-tools:ro" \
            localhost/azldev-runner python3 /kernel-update-tools/kernel-build-matrix.py)"
          export BASELINE_MATRIX
          bash "$tools/prepare-kernel-bump.sh"
      - name: Share candidate patch and validation notes
        id: share
        if: steps.prepare.outputs.candidate_tree != ''
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: kernel-candidate-${{ github.run_attempt }}
          path: |
            base/build/work/scratch/kernel.patch
            base/build/work/scratch/kernel-status
          if-no-files-found: error
          retention-days: 7
  build_headers:
    needs: [sync_fork_base, prepare_candidate]
    if: needs.prepare_candidate.outputs.candidate_tree != ''
    name: kernel-headers (${{ matrix.arch }})
    runs-on: ${{ matrix.runner }}
    timeout-minutes: 45
    permissions:
      contents: read
    strategy:
      fail-fast: false
      max-parallel: 2
      matrix:
        include: ${{ fromJSON(needs.prepare_candidate.outputs.header_matrix || '[]') }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: microsoft/azurelinux
          ref: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          fetch-depth: 0
          persist-credentials: false
      - name: Checkout kernel update tooling
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: christopherco/CBL-Mariner
          ref: ${{ github.sha }}
          path: base/build/work/kernel-update-tools
          sparse-checkout: |
            scripts/ci/kernel/update
          sparse-checkout-cone-mode: true
          fetch-depth: 1
          persist-credentials: false
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          artifact-ids: ${{ needs.prepare_candidate.outputs.candidate_artifact }}
          path: base/build/work/scratch
      - name: Build and verify the candidate kernel-headers RPM
        id: rpm
        env:
          EXPECTED_ARCH: ${{ matrix.arch }}
          BINARY: ${{ matrix.binary }}
          BASELINE_SHA: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          CANDIDATE_TREE: ${{ needs.prepare_candidate.outputs.candidate_tree }}
        run: |
          set -euo pipefail
          if [[ "$(uname -m)" != "$EXPECTED_ARCH" ]]; then
            printf 'Expected native %s runner, got %s\n' "$EXPECTED_ARCH" "$(uname -m)" >&2
            exit 1
          fi
          if [[ "$(git rev-parse HEAD)" != "$BASELINE_SHA" ]]; then
            echo 'microsoft/azurelinux:4.0 moved after candidate preparation; rerun required.' >&2
            exit 1
          fi
          git apply --index base/build/work/scratch/kernel.patch
          if [[ "$(git write-tree)" != "$CANDIDATE_TREE" ]]; then
            echo 'Candidate tree differs from the prepared update' >&2
            exit 1
          fi
          git -c user.name='Azure Linux Automation' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
            -c core.hooksPath=/dev/null commit -m 'ci: stage validated kernel update for build'
          containers=.github/workflows/containers
          docker build --build-arg "UID=$(id -u)" \
            --build-arg "AZLDEV_VERSION=$(cat .azldev-version)" \
            -t localhost/azldev-runner -f "$containers/azldev-runner.Dockerfile" "$containers"
          timeout 25m docker run --rm --cap-add=SYS_ADMIN --security-opt seccomp=unconfined \
            --security-opt apparmor=unconfined -v "$GITHUB_WORKSPACE:/workdir" \
            localhost/azldev-runner azldev -C /workdir comp build -p kernel-headers
          result="$PWD/base/build/work/scratch/kernel-result-$GITHUB_RUN_ATTEMPT-kernel-headers-$EXPECTED_ARCH"
          mkdir -p "$result"
          : > "$result/notes.md"
          if [[ ! -d base/out/rpms || -z "$(find base/out/rpms -type f \
            -name "$BINARY-[0-9]*.${EXPECTED_ARCH}.rpm" -print -quit)" ]]; then
            printf 'No %s binary RPM produced for %s\n' "$BINARY" "$EXPECTED_ARCH" >&2
            exit 1
          fi
          git diff --exit-code HEAD
          echo passed > "$result/status"
          echo 'share=true' >> "$GITHUB_OUTPUT"
          printf '%s binary RPM verified for %s. No RPMs uploaded.\n' \
            "$BINARY" "$EXPECTED_ARCH" > "$result/notes.md"
          cat -- "$result/notes.md"
      - name: Share kernel-headers RPM outcome
        if: ${{ !cancelled() && steps.rpm.outputs.share == 'true' }}
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: kernel-result-${{ github.run_attempt }}-kernel-headers-${{ matrix.arch }}
          path: base/build/work/scratch/kernel-result-${{ github.run_attempt }}-kernel-headers-${{ matrix.arch }}/
          if-no-files-found: error
          retention-days: 7
  # Each architecture runs its own probe -> plan -> build chain, so neither waits
  # for the other. The aarch64 jobs reuse the x86_64 definitions through YAML
  # anchors; `gh aw compile` expands them into ordinary jobs in the lock file.
  probe_kernel_x86_64: &probe_kernel
    needs: [sync_fork_base, prepare_candidate]
    if: needs.prepare_candidate.outputs.candidate_tree != ''
    name: kernel initial probe (${{ matrix.arch }})
    runs-on: ${{ matrix.runner }}
    # As long as GitHub allows, so that even the slowest build has time left for its boot test.
    timeout-minutes: 360
    permissions:
      contents: read
    outputs:
      outcome: ${{ steps.probe.outputs.outcome }}
      booted: ${{ steps.boot.outcome == 'success' }}
    strategy:
      matrix:
        include: ${{ fromJSON(needs.prepare_candidate.outputs.kernel_matrix_x86_64 || '[]') }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: microsoft/azurelinux
          ref: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          fetch-depth: 0
          persist-credentials: false
      - name: Checkout kernel update tooling
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: christopherco/CBL-Mariner
          ref: ${{ github.sha }}
          path: base/build/work/kernel-update-tools
          sparse-checkout: |
            scripts/ci/kernel/update
          sparse-checkout-cone-mode: true
          fetch-depth: 1
          persist-credentials: false
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          artifact-ids: ${{ needs.prepare_candidate.outputs.candidate_artifact }}
          path: base/build/work/scratch
      - name: Build the initial kernel candidate
        id: probe
        env:
          EXPECTED_ARCH: ${{ matrix.arch }}
          BINARY: ${{ matrix.binary }}
          BASELINE_SHA: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          CANDIDATE_TREE: ${{ needs.prepare_candidate.outputs.candidate_tree }}
        run: |
          set -euo pipefail
          if [[ "$(uname -m)" != "$EXPECTED_ARCH" ]]; then
            printf 'Expected native %s runner, got %s\n' "$EXPECTED_ARCH" "$(uname -m)" >&2
            exit 1
          fi
          if [[ "$(git rev-parse HEAD)" != "$BASELINE_SHA" ]]; then
            echo 'microsoft/azurelinux:4.0 moved after candidate preparation; rerun required.' >&2
            exit 1
          fi
          git apply --index base/build/work/scratch/kernel.patch
          if [[ "$(git write-tree)" != "$CANDIDATE_TREE" ]]; then
            echo 'Candidate tree differs from the prepared update' >&2
            exit 1
          fi
          git -c user.name='Azure Linux Automation' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
            -c core.hooksPath=/dev/null commit -m 'ci: stage kernel candidate for initial build'
          containers=.github/workflows/containers
          docker build --build-arg "UID=$(id -u)" \
            --build-arg "AZLDEV_VERSION=$(cat .azldev-version)" \
            -t localhost/azldev-runner -f "$containers/azldev-runner.Dockerfile" "$containers"
          result="$PWD/base/build/work/scratch/kernel-probe-$GITHUB_RUN_ATTEMPT-kernel-$EXPECTED_ARCH"
          mkdir -p "$result"
          : > "$result/notes.md"
          if timeout 280m docker run --rm --cap-add=SYS_ADMIN --security-opt seccomp=unconfined \
            --security-opt apparmor=unconfined -v "$GITHUB_WORKSPACE:/workdir" \
            localhost/azldev-runner azldev -C /workdir comp build -p kernel; then
            if [[ ! -d base/out/rpms || -z "$(find base/out/rpms -type f \
              -name "$BINARY-[0-9]*.${EXPECTED_ARCH}.rpm" -print -quit)" ]]; then
              printf 'No %s binary RPM produced for %s\n' "$BINARY" "$EXPECTED_ARCH" >&2
              exit 1
            fi
            echo passed > "$result/status"
            echo "Initial $EXPECTED_ARCH kernel candidate was built; no permutation is needed." > "$result/notes.md"
          else
            rc=$?
            shopt -s nullglob
            logs=(base/build/work/kernel/*/rpm-build-*/build.log)
            if [[ "${#logs[@]}" != 1 ]]; then
              printf 'Initial kernel build failed with rc=%s without exactly one RPM build log.\n' "$rc" >&2
              exit 1
            fi
            cp -- "${logs[0]}" "$result/build.log"
            echo failed > "$result/status"
            printf 'Initial %s kernel candidate failed with rc=%s; planning complete Kconfig permutations.\n' \
              "$EXPECTED_ARCH" "$rc" > "$result/notes.md"
            echo 'Kernel RPM failure diagnostics:'
            grep -aE 'Kconfig symbols|Unsupported CONFIG_|Found .*config items|after generation|Mismatches found|Bad exit status|^error:' \
              "${logs[0]}" | tail -n 40 | LC_ALL=C tr -cd '\11\12\40-\176' | sed 's/^/  /' || :
          fi
          git diff --exit-code HEAD
          printf 'outcome=%s\nshare=true\n' "$(cat -- "$result/status")" >> "$GITHUB_OUTPUT"
      # The build is finished and keeps its result, whatever happens here. In
      # particular, a failed boot is never a reason to plan Kconfig repairs.
      - name: Boot the kernel that was built
        id: boot
        if: steps.probe.outputs.outcome == 'passed'
        continue-on-error: true
        timeout-minutes: 50
        env:
          RESULT: base/build/work/scratch/kernel-probe-${{ github.run_attempt }}-kernel-${{ matrix.arch }}
        run: |
          set -euo pipefail
          tools=base/build/work/kernel-update-tools/scripts/ci/kernel/update
          bash "$tools/boot-built-kernel.sh" base/out/rpms "$RESULT"
      - name: Share the initial kernel probe evidence
        if: ${{ !cancelled() && steps.probe.outputs.share == 'true' }}
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: kernel-probe-${{ github.run_attempt }}-kernel-${{ matrix.arch }}
          path: base/build/work/scratch/kernel-probe-${{ github.run_attempt }}-kernel-${{ matrix.arch }}/
          if-no-files-found: error
          retention-days: 7
  probe_kernel_aarch64:
    <<: *probe_kernel
    strategy:
      matrix:
        include: ${{ fromJSON(needs.prepare_candidate.outputs.kernel_matrix_aarch64 || '[]') }}
  # Skipped when the initial build passed: that architecture plans nothing.
  plan_kconfig_x86_64: &plan_kconfig
    needs: [sync_fork_base, prepare_candidate, probe_kernel_x86_64]
    if: needs.probe_kernel_x86_64.outputs.outcome == 'failed'
    name: Kconfig plan (x86_64)
    runs-on: ubuntu-24.04
    timeout-minutes: 30
    permissions:
      contents: read
    outputs:
      permutation_matrix: ${{ steps.plan.outputs.permutation_matrix }}
    env:
      PLAN_ARCH: x86_64
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: microsoft/azurelinux
          ref: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          fetch-depth: 0
          persist-credentials: false
      - name: Checkout kernel update tooling
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: christopherco/CBL-Mariner
          ref: ${{ github.sha }}
          path: base/build/work/kernel-update-tools
          sparse-checkout: |
            scripts/ci/kernel/update
          sparse-checkout-cone-mode: true
          fetch-depth: 1
          persist-credentials: false
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          artifact-ids: ${{ needs.prepare_candidate.outputs.candidate_artifact }}
          path: base/build/work/scratch
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          name: kernel-probe-${{ github.run_attempt }}-kernel-${{ env.PLAN_ARCH }}
          path: base/build/work/scratch/kernel-probe-${{ github.run_attempt }}-kernel-${{ env.PLAN_ARCH }}
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: '3.12'
      - name: Enumerate all bounded Kconfig permutations
        id: plan
        env:
          BASELINE_SHA: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          CANDIDATE_TREE: ${{ needs.prepare_candidate.outputs.candidate_tree }}
          OLD_KERNEL_COMMIT: ${{ needs.prepare_candidate.outputs.old_kernel_commit }}
          NEW_KERNEL_COMMIT: ${{ needs.prepare_candidate.outputs.new_kernel_commit }}
          GH_TOKEN: ${{ github.token }}
        run: |
          set -euo pipefail
          if [[ "$(git rev-parse HEAD)" != "$BASELINE_SHA" ]]; then
            echo 'Upstream checkout does not match the captured baseline.' >&2
            exit 1
          fi
          git apply --index base/build/work/scratch/kernel.patch
          test "$(git write-tree)" = "$CANDIDATE_TREE"
          git -c user.name='Azure Linux Automation' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
            -c core.hooksPath=/dev/null commit -m 'ci: stage kernel candidate for Kconfig planning'
          tools="$GITHUB_WORKSPACE/base/build/work/kernel-update-tools/scripts/ci/kernel/update"
          scratch="$PWD/base/build/work/scratch"
          probe_dir="$scratch/kernel-probe-$GITHUB_RUN_ATTEMPT-kernel-$PLAN_ARCH"
          if [[ "$(cat -- "$probe_dir/status")" != failed || ! -s "$probe_dir/build.log" ]]; then
            echo "Missing initial kernel failure evidence for $PLAN_ARCH." >&2
            exit 1
          fi
          # The artifact holds its own named directory, so every consumer unpacks it
          # to the same path whether one architecture planned or both did.
          plan_name="kernel-permutation-plan-$GITHUB_RUN_ATTEMPT-$PLAN_ARCH"
          plan_dir="$scratch/kernel-permutation-plan-artifact-$GITHUB_RUN_ATTEMPT-$PLAN_ARCH/$plan_name"
          matrix_file="$scratch/kernel-permutation-matrix.json"
          python3 "$tools/repair-kernel-config.py" plan \
            --arch "$PLAN_ARCH" \
            --failed-log "$probe_dir/build.log" \
            --config-dir "$PWD" \
            --old "$OLD_KERNEL_COMMIT" \
            --target "$NEW_KERNEL_COMMIT" \
            --policy "$tools/update.toml" \
            --output-dir "$plan_dir" \
            --output "$matrix_file" \
            --summary "$GITHUB_STEP_SUMMARY"
          permutation_count="$(python3 -c \
            'import json,sys; print(json.load(open(sys.argv[1]))["permutation_count"])' \
            "$plan_dir/manifest.json")"
          permutation_matrix="$(cat -- "$matrix_file")"
          printf 'permutation_matrix=%s\n' "$permutation_matrix" >> "$GITHUB_OUTPUT"
          printf 'Planned %s complete Kconfig permutation(s) for %s; the matrix is not truncated.\n' \
            "$permutation_count" "$PLAN_ARCH"
      - name: Share the Kconfig permutation plan
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: kernel-permutation-plan-${{ github.run_attempt }}-${{ env.PLAN_ARCH }}
          path: base/build/work/scratch/kernel-permutation-plan-artifact-${{ github.run_attempt }}-${{ env.PLAN_ARCH }}/
          if-no-files-found: error
          retention-days: 7
  plan_kconfig_aarch64:
    <<: *plan_kconfig
    needs: [sync_fork_base, prepare_candidate, probe_kernel_aarch64]
    if: needs.probe_kernel_aarch64.outputs.outcome == 'failed'
    name: Kconfig plan (aarch64)
    env:
      PLAN_ARCH: aarch64
  build_kconfig_x86_64: &build_kconfig
    needs: [sync_fork_base, prepare_candidate, plan_kconfig_x86_64]
    name: >-
      Kconfig ${{ matrix.arch }} / ${{ matrix.permutation_id }} /
      ${{ matrix.change_summary }} / ${{ matrix.causal_summary }}
    runs-on: ${{ matrix.runner }}
    timeout-minutes: 360
    permissions:
      contents: read
    strategy:
      fail-fast: false
      max-parallel: 4
      matrix:
        include: ${{ fromJSON(needs.plan_kconfig_x86_64.outputs.permutation_matrix || '[]') }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: microsoft/azurelinux
          ref: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          fetch-depth: 0
          persist-credentials: false
      - name: Checkout kernel update tooling
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: christopherco/CBL-Mariner
          ref: ${{ github.sha }}
          path: base/build/work/kernel-update-tools
          sparse-checkout: |
            scripts/ci/kernel/update
          sparse-checkout-cone-mode: true
          fetch-depth: 1
          persist-credentials: false
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          artifact-ids: ${{ needs.prepare_candidate.outputs.candidate_artifact }}
          path: base/build/work/scratch
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          name: kernel-permutation-plan-${{ github.run_attempt }}-${{ matrix.arch }}
          path: base/build/work/scratch
      - name: Build the labeled Kconfig permutation
        id: rpm
        env:
          EXPECTED_ARCH: ${{ matrix.arch }}
          PERMUTATION_ID: ${{ matrix.permutation_id }}
          PERMUTATION_LABEL: ${{ matrix.label }}
          CHANGE_SUMMARY: ${{ matrix.change_summary }}
          CAUSAL_SUMMARY: ${{ matrix.causal_summary }}
          CONFIG_PATH: ${{ matrix.config_path }}
          BASELINE_SHA: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          CANDIDATE_TREE: ${{ needs.prepare_candidate.outputs.candidate_tree }}
        run: |
          set -euo pipefail
          if [[ "$(uname -m)" != "$EXPECTED_ARCH" ]]; then
            printf 'Expected native %s runner, got %s\n' "$EXPECTED_ARCH" "$(uname -m)" >&2
            exit 1
          fi
          if [[ "$(git rev-parse HEAD)" != "$BASELINE_SHA" ]]; then
            echo 'microsoft/azurelinux:4.0 moved after permutation planning; rerun required.' >&2
            exit 1
          fi
          git apply --index base/build/work/scratch/kernel.patch
          test "$(git write-tree)" = "$CANDIDATE_TREE"
          git -c user.name='Azure Linux Automation' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
            -c core.hooksPath=/dev/null commit -m "ci: stage $PERMUTATION_ID"
          tools="$GITHUB_WORKSPACE/base/build/work/kernel-update-tools/scripts/ci/kernel/update"
          plan_dir="$PWD/base/build/work/scratch/kernel-permutation-plan-$GITHUB_RUN_ATTEMPT-$EXPECTED_ARCH"
          config="$plan_dir/$CONFIG_PATH"
          metadata="$(dirname -- "$config")/permutation.json"
          python3 - "$metadata" "$PERMUTATION_ID" "$EXPECTED_ARCH" <<'PY'
          import json
          import sys
          from pathlib import Path

          row = json.loads(Path(sys.argv[1]).read_text())
          if row["id"] != sys.argv[2] or row["arch"] != sys.argv[3]:
              raise SystemExit("Permutation metadata does not match this matrix row")
          PY
          result_name="kernel-permutation-result-$GITHUB_RUN_ATTEMPT-$PERMUTATION_ID"
          artifact_root="$PWD/base/build/work/scratch/kernel-permutation-artifact-$GITHUB_RUN_ATTEMPT-$PERMUTATION_ID"
          result="$artifact_root/$result_name"
          mkdir -p "$result"
          cp -- "$metadata" "$result/permutation.json"
          cp -- "$config" "base/comps/kernel/6.18-$EXPECTED_ARCH-azl.config"
          cp -- "base/comps/kernel/6.18-$EXPECTED_ARCH-azl.config" "$result/repaired.config"
          printf 'Permutation %s (%s)\nExact config changes: %s\nCausal commits: %s\n' \
            "$PERMUTATION_ID" "$EXPECTED_ARCH" "$CHANGE_SUMMARY" "$CAUSAL_SUMMARY" | tee "$result/notes.md"
          printf '## %s\n\n- Architecture: `%s`\n- Label: %s\n- Changes: %s\n- Causal commits: %s\n' \
            "$PERMUTATION_ID" "$EXPECTED_ARCH" "$PERMUTATION_LABEL" "$CHANGE_SUMMARY" "$CAUSAL_SUMMARY" \
            >> "$GITHUB_STEP_SUMMARY"
          containers=.github/workflows/containers
          docker build --build-arg "UID=$(id -u)" \
            --build-arg "AZLDEV_VERSION=$(cat .azldev-version)" \
            -t localhost/azldev-runner -f "$containers/azldev-runner.Dockerfile" "$containers"
          bash "$tools/refresh-kernel-retry.sh" "$EXPECTED_ARCH"
          if timeout 280m docker run --rm --cap-add=SYS_ADMIN --security-opt seccomp=unconfined \
            --security-opt apparmor=unconfined -v "$GITHUB_WORKSPACE:/workdir" \
            localhost/azldev-runner azldev -C /workdir comp build -p kernel; then
            if [[ ! -d base/out/rpms || -z "$(find base/out/rpms -type f \
              -name "kernel-core-[0-9]*.${EXPECTED_ARCH}.rpm" -print -quit)" ]]; then
              printf 'No kernel-core binary RPM produced for %s / %s\n' \
                "$EXPECTED_ARCH" "$PERMUTATION_ID" >&2
              exit 1
            fi
            echo passed > "$result/status"
            outcome=passed
          else
            rc=$?
            shopt -s nullglob
            logs=(base/build/work/kernel/*/rpm-build-*/build.log)
            if [[ "${#logs[@]}" != 1 ]]; then
              printf '%s failed with rc=%s without exactly one RPM build log.\n' "$PERMUTATION_ID" "$rc" >&2
              exit 1
            fi
            cp -- "${logs[0]}" "$result/build.log"
            echo failed > "$result/status"
            outcome=failed
          fi
          git diff --exit-code HEAD
          printf 'Build: %s\n' "$outcome" | tee -a "$result/notes.md"
          printf '\n- Build: **%s**\n' "$outcome" >> "$GITHUB_STEP_SUMMARY"
          printf 'outcome=%s\nshare=true\n' "$outcome" >> "$GITHUB_OUTPUT"
      - name: Boot the kernel that was built
        if: steps.rpm.outputs.outcome == 'passed'
        continue-on-error: true
        timeout-minutes: 50
        env:
          ARTIFACT: base/build/work/scratch/kernel-permutation-artifact-${{ github.run_attempt }}-${{ matrix.permutation_id }}
          RESULT_NAME: kernel-permutation-result-${{ github.run_attempt }}-${{ matrix.permutation_id }}
        run: |
          set -euo pipefail
          tools=base/build/work/kernel-update-tools/scripts/ci/kernel/update
          bash "$tools/boot-built-kernel.sh" base/out/rpms "$ARTIFACT/$RESULT_NAME"
      - name: Share the labeled permutation outcome
        if: ${{ !cancelled() && steps.rpm.outputs.share == 'true' }}
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: kernel-permutation-result-${{ github.run_attempt }}-${{ matrix.permutation_id }}
          path: base/build/work/scratch/kernel-permutation-artifact-${{ github.run_attempt }}-${{ matrix.permutation_id }}/
          if-no-files-found: error
          retention-days: 7
  build_kconfig_aarch64:
    <<: *build_kconfig
    needs: [sync_fork_base, prepare_candidate, plan_kconfig_aarch64]
    strategy:
      fail-fast: false
      max-parallel: 4
      matrix:
        include: ${{ fromJSON(needs.plan_kconfig_aarch64.outputs.permutation_matrix || '[]') }}
  finalize_candidate:
    needs:
      - sync_fork_base
      - prepare_candidate
      - build_headers
      - probe_kernel_x86_64
      - probe_kernel_aarch64
      - plan_kconfig_x86_64
      - plan_kconfig_aarch64
      - build_kconfig_x86_64
      - build_kconfig_aarch64
    # Waits for both architectures. Skipped plan and build jobs mean that initial
    # build passed; any failure or cancellation publishes nothing. Keep this bare:
    # gh-aw folds it with a trailing newline, and GitHub's parser turns an
    # expression marker followed by any text into a string, not a boolean.
    if: >-
      !cancelled() &&
      needs.prepare_candidate.result == 'success' &&
      needs.build_headers.result == 'success' &&
      needs.probe_kernel_x86_64.result == 'success' &&
      needs.probe_kernel_aarch64.result == 'success' &&
      !contains(needs.*.result, 'failure') &&
      !contains(needs.*.result, 'cancelled')
    runs-on: ubuntu-24.04
    timeout-minutes: 30
    permissions:
      contents: read
    outputs:
      artifact: ${{ steps.share.outputs.artifact-id }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: microsoft/azurelinux
          ref: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          fetch-depth: 0
          persist-credentials: false
      - name: Checkout kernel update tooling
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: christopherco/CBL-Mariner
          ref: ${{ github.sha }}
          path: base/build/work/kernel-update-tools
          sparse-checkout: |
            scripts/ci/kernel/update
          sparse-checkout-cone-mode: true
          fetch-depth: 1
          persist-credentials: false
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          artifact-ids: ${{ needs.prepare_candidate.outputs.candidate_artifact }}
          path: base/build/work/scratch
      # Evidence that must exist is fetched by exact name, so a gap fails here.
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          name: kernel-result-${{ github.run_attempt }}-kernel-headers-x86_64
          path: base/build/work/scratch/kernel-result-${{ github.run_attempt }}-kernel-headers-x86_64
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          name: kernel-result-${{ github.run_attempt }}-kernel-headers-aarch64
          path: base/build/work/scratch/kernel-result-${{ github.run_attempt }}-kernel-headers-aarch64
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          name: kernel-probe-${{ github.run_attempt }}-kernel-x86_64
          path: base/build/work/scratch/kernel-probe-${{ github.run_attempt }}-kernel-x86_64
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          name: kernel-probe-${{ github.run_attempt }}-kernel-aarch64
          path: base/build/work/scratch/kernel-probe-${{ github.run_attempt }}-kernel-aarch64
      # Zero, one or two plans, and their results, each unpack to a fixed path.
      # finalize-kernel-retry.sh decides which ones the probe results require.
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          pattern: kernel-permutation-plan-${{ github.run_attempt }}-*
          path: base/build/work/scratch
          merge-multiple: true
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          pattern: kernel-permutation-result-${{ github.run_attempt }}-*
          path: base/build/work/scratch
          merge-multiple: true
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: '3.12'
      - name: Finalize the candidate with the recorded RPM outcomes
        env:
          BASELINE_SHA: ${{ needs.sync_fork_base.outputs.baseline_sha }}
          CANDIDATE_TREE: ${{ needs.prepare_candidate.outputs.candidate_tree }}
        run: |
          set -euo pipefail
          bash "$GITHUB_WORKSPACE/base/build/work/kernel-update-tools/scripts/ci/kernel/update/finalize-kernel-retry.sh"
      - name: Share final candidate
        id: share
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: final-kernel-candidate-${{ github.run_attempt }}
          path: |
            base/build/work/scratch/kernel.patch
            base/build/work/scratch/kernel-status
          if-no-files-found: error
          retention-days: 7
  agent:
    needs: [sync_fork_base, finalize_candidate]
    if: ${{ !cancelled() && needs.activation.result == 'success' && needs.sync_fork_base.result == 'success' && needs.finalize_candidate.result == 'success' }}
  # The only job that may write issues. It runs after any failure or cancellation,
  # and `status-only` keeps it away from everything the agent wrote.
  stuck_notice:
    needs:
      - check_update
      - pre_activation
      - activation
      - sync_fork_base
      - prepare_candidate
      - build_headers
      - probe_kernel_x86_64
      - probe_kernel_aarch64
      - plan_kconfig_x86_64
      - plan_kconfig_aarch64
      - build_kconfig_x86_64
      - build_kconfig_aarch64
      - finalize_candidate
      - agent
      - detection
      - safe_outputs
    detection-gate: status-only
    if: always() && needs.check_update.result == 'success'
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    permissions:
      actions: read
      checks: read
      contents: read
      issues: write
      pull-requests: read
    env:
      # gh-aw lets a status-only job read this only through `env`, not in its own `if`.
      ACTION: ${{ needs.check_update.outputs.action }}
    steps:
      - <<: *checkout_tooling
        if: contains(fromJSON('["build", "close", "test-notice"]'), env.ACTION)
      - name: Open, update or close the notice
        if: contains(fromJSON('["build", "close", "test-notice"]'), env.ACTION)
        env:
          GH_TOKEN: ${{ github.token }}
          VERSION: ${{ needs.check_update.outputs.version }}
          IGNORE_OPEN_PRS: ${{ inputs.ignore_open_prs }}
          FORK_SHA: ${{ needs.sync_fork_base.outputs.fork_sha }}
          SYNC_REFUSAL: ${{ needs.sync_fork_base.outputs.refusal }}
          FIRST_BUILD_X86_64: ${{ needs.probe_kernel_x86_64.outputs.outcome }}
          FIRST_BUILD_AARCH64: ${{ needs.probe_kernel_aarch64.outputs.outcome }}
          FIRST_BOOT_X86_64: ${{ needs.probe_kernel_x86_64.outputs.booted }}
          FIRST_BOOT_AARCH64: ${{ needs.probe_kernel_aarch64.outputs.booted }}
          PULL_REQUEST: ${{ needs.safe_outputs.outputs.created_pr_url }}
          RESULTS: >-
            {
            "pre_activation": "${{ needs.pre_activation.result }}",
            "activation": "${{ needs.activation.result }}",
            "sync_fork_base": "${{ needs.sync_fork_base.result }}",
            "prepare_candidate": "${{ needs.prepare_candidate.result }}",
            "build_headers": "${{ needs.build_headers.result }}",
            "probe_kernel_x86_64": "${{ needs.probe_kernel_x86_64.result }}",
            "probe_kernel_aarch64": "${{ needs.probe_kernel_aarch64.result }}",
            "plan_kconfig_x86_64": "${{ needs.plan_kconfig_x86_64.result }}",
            "plan_kconfig_aarch64": "${{ needs.plan_kconfig_aarch64.result }}",
            "build_kconfig_x86_64": "${{ needs.build_kconfig_x86_64.result }}",
            "build_kconfig_aarch64": "${{ needs.build_kconfig_aarch64.result }}",
            "finalize_candidate": "${{ needs.finalize_candidate.result }}",
            "agent": "${{ needs.agent.result }}",
            "detection": "${{ needs.detection.result }}",
            "safe_outputs": "${{ needs.safe_outputs.result }}"
            }
        run: python3 scripts/ci/kernel/update/track-kernel-update.py notice
pre-agent-steps:
  - name: Checkout the synchronized fork baseline
    uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
    with:
      repository: christopherco/CBL-Mariner
      ref: ${{ needs.sync_fork_base.outputs.baseline_sha }}
      token: ${{ github.token }}
      fetch-depth: 0
      persist-credentials: false
  - name: Retrieve the finalized candidate
    uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
    with:
      artifact-ids: ${{ needs.finalize_candidate.outputs.artifact }}
      path: base/build/work/scratch
safe-outputs:
  github-token: ${{ secrets.GITHUB_TOKEN }}
  report-failure-as-issue: false
  report-failed-jobs: false
  report-incomplete:
    create-issue: false
  report-missing-tool:
    create-issue: false
  report-missing-data:
    create-issue: false
  threat-detection:
    engine:
      id: copilot
      model: claude-haiku-5.5
    continue-on-error: false
    report-as-issue: false
    steps:
      # gh-aw checks out a repository in this job only when the agent produced a
      # patch, so a noop run has nothing to retarget. A custom condition replaces
      # the one gh-aw adds; `always()` keeps patch runs the same as with that one.
      - name: Retarget patch context to the synchronized fork 4.0
        if: always() && needs.agent.outputs.has_patch == 'true'
        env:
          FORK_TOKEN: ${{ github.token }}
        run: |
          set -euo pipefail
          git -C "$GITHUB_WORKSPACE" remote set-url origin https://github.com/christopherco/CBL-Mariner.git
          auth="$(printf 'x-access-token:%s' "$FORK_TOKEN" | base64 -w 0)"
          git -C "$GITHUB_WORKSPACE" -c "http.https://github.com/.extraheader=AUTHORIZATION: basic $auth" \
            fetch --no-tags --depth=1 origin refs/heads/4.0
          unset auth
          git -C "$GITHUB_WORKSPACE" switch --detach --force FETCH_HEAD
  create-pull-request:
    target-repo: christopherco/CBL-Mariner
    base-branch: '4.0'
    allowed-branches: ['automation/4.0/kernel-update-*']
    title-prefix: 'feat(kernel): update kernel and headers to '
    draft: true
    max: 1
    fallback-as-issue: false
    auto-close-issue: false
    stacked: false
    protected-files: blocked
    allowed-files:
      - base/comps/kernel/kernel.comp.toml
      - base/comps/kernel/kernel.spec
      - base/comps/kernel/sources
      - base/comps/kernel/6.18-*-azl.config
      - base/comps/kernel-headers/kernel-headers.comp.toml
      - base/comps/kernel-headers/kernel-headers.spec
      - locks/kernel.lock
      - locks/kernel-headers.lock
      - specs/k/kernel/kernel.spec
      - specs/k/kernel/sources
      - specs/k/kernel/6.18-*-azl.config
      - specs/k/kernel-headers/kernel-headers.spec
      - specs/k/kernel-headers/sources
---

# Update the Azure Linux 4.0 kernel

Produce one reviewable Azure Linux 4.0 PR change updating `kernel` and
`kernel-headers` to the newest eligible `rolling-lts/azl4` tag. Read `AGENTS.md`,
`CONTRIBUTING.md`, `base/comps/AGENTS.md`, and the azldev component finalization
skill. Follow the packaging pattern in microsoft/azurelinux#20253 and newer
4.0 kernel bump commits, not the conventions of older Azure Linux branches.

## Upstream-source, fork-output mode

The workflow runs daily or by hand on `christopherco/4.0/kernel-update-pilot`
in `christopherco/CBL-Mariner`. That branch selects the workflow definition only.
A read-only first job chose the version: the newest eligible tag that upstream
`4.0` does not have. The sync job then resolves `microsoft/azurelinux:4.0` once,
and creates or fast-forwards the fork's `4.0` branch to that exact commit. All
candidate preparation and validation uses the captured upstream SHA; PR publication
uses the synchronized fork `4.0` base. The workflow's own commit is used only to
supply a read-only `scripts/ci/kernel/update` helper checkout; those helpers stay
outside the candidate tree. Do not substitute the workflow's ref, its `GITHUB_SHA` event
value, or an existing PR branch for the baseline.

The workflow builds `kernel-headers` and an initial `kernel` candidate on native
x86_64 and arm64 runners. Each architecture runs its own initial kernel build,
Kconfig plan and permutation builds without waiting for the other, and plans
nothing when its initial build passes. Finalization waits for both header builds
and both architectures. If planning is refused or a job breaks on one
architecture, the other still finishes and keeps its results, but no draft is
published.
The `scripts/ci/kernel/update/update.toml` recipe holds the kernel's ref policy
and expected RPMs. The matrix is checked against both baseline and candidate
rendered specs using target-specific `azldev comp query` calls. An excluded
target, missing expected RPM, or parse failure requires a maintainer.
For every failed initial kernel build, the planner diagnoses only recognized
Kconfig policy output, resolves immutable upstream evidence, and emits the
complete deduplicated Cartesian product of generated and verified
policy-preserving alternatives. Each architecture has its own configured cap of 8
permutations; exceeding it must fail rather than truncate. Each alternative is
rebuilt independently, at most four at once per architecture, and its exact
change, causal commit, and result are retained.
An architecture-specific `make listnewconfig` wrapper may contain one or more
exact generated assignment lines. Each line is retained as a fixed addition in
every permutation only after verifying that its symbol is absent from the old
endpoint and its direct target default introduced the same value. Duplicate,
conflicting, malformed, or unrecognized lines require maintainer review.
Each build job then boots the kernel it built: in QEMU, through UEFI, from a small
Azure Linux 4.0 root filesystem. A kernel that fails to boot does not count as
passed, but it never leads to a Kconfig plan. A boot that could not be tested does
not change the selection; it adds a **Needs maintainer review** flag.
The only exception to requiring a selected kernel to pass is when every kernel of an
architecture failed to build or to boot; then retain one deterministic concrete
candidate and publish a **Blocked** draft.
RPMs and SRPMs stay in each build runner's `base/out/` and are not uploaded.
Kernel headers are never repaired. Verify upstream renames and disabled-symbol
removals. For a tristate mismatch, always include the Kconfig-generated value;
include an option that preserves the requested mode only when upstream history
verifies the minimal dependency promotion. Selection prefers a passing generated
configuration, uses the deterministic least-invasive option among passing
results, and keeps a clearly **Blocked** concrete option if none pass. Treat all
choices as proposals requiring maintainer review. Never plan outside recognized
Kconfig diagnostics or with incomplete build evidence.

Open at most one draft PR in `christopherco/CBL-Mariner` against `4.0`. Use head
branch `automation/4.0/kernel-update-<version>` and use `<version>` as the title
(the safe output adds the prefix). Do not open a second PR for the same version:
if an open PR against fork `4.0` already pins `<version>` in
`base/comps/kernel/kernel.comp.toml`, `noop` and name it. PRs for other versions
do not matter, whatever their titles say. A person can start a run that ignores
open PRs; this run does so: "${{ inputs.ignore_open_prs }}". Only if that says
"true", open the draft even if another PR pins the same version.

## Prepare and validate the bump

1. Read `kernel-status` and inspect `kernel.patch` in `base/build/work/scratch/`.
   The trusted pre-step compares numeric `rolling-lts/azl4` tags, verifies the
   archive SHA-512, refreshes the component locks and renders both specs using
   the pinned azldev in the existing mock runner. If it did not produce a
   finalized patch, `noop`; do not recreate or repair it in the agent sandbox.
2. Do not add edits to the finalized patch. A **Blocked** patch includes the
   attempted edits for review; do not describe them as validated repairs.
3. Before applying the patch, verify the synchronized fork `HEAD` matches its
   recorded starting SHA.
   Apply it with `git apply --index`, confirm `git diff --cached --check`, and
   commit it once with a Conventional Commit and body. Report the RPM build and
   boot results from `kernel-status`.
4. Review the final diff and check it for secrets. Request exactly one configured
   safe output: `create_pull_request` to open a draft, or `noop` with a
   concrete reason. Include the captured `microsoft/azurelinux:4.0` baseline SHA,
   previous and target versions, tag ref and commit ID, verified archive
   digest, changed-file list and a short **Validation** bullet list of checks
   actually run. Report the
   outcome separately for each architecture from `kernel-status`; never claim
   a failed permutation passed. If the status says **Blocked**, put that notice at
   the top of the draft. Keep every **Needs maintainer review** flag. Copy each
   boot result as it is written there, and the sentence about the limits of the
   boot tests; never describe a boot that was not tested as a pass. If
   `kernel-status` contains **Kconfig changes**,
   copy its bullets and full commit URLs into the PR description, one per
   symbol and architecture, preserving each architecture's rebuild result.
   Do not add a general upstream review section
   or post separate comments. Omit **Kconfig changes** when there are none.
   Omit the base field from the safe-output request; the configured base is fixed.

**DO NOT** change other components, dependencies, distro policy, manifests
outside the two component definitions, CI, or agent instructions. **DO NOT**
hand-edit locks or rendered specs, disable tests, accept an unverified source,
or fix unrelated failures. **DO NOT** push directly, update a human or fork PR,
force-push, merge, or request review. Leave acceptance to maintainers.
