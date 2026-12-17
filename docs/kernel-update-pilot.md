# Azure Linux 4.0 kernel update pilot

This manual workflow is limited to the `christopherco/CBL-Mariner` fork. Once
the pilot branch is published there, run:

```bash
gh workflow run kernel-update-pilot.lock.yml -R christopherco/CBL-Mariner \
  --ref christopherco/4.0/kernel-update-pilot
```

If a newer eligible tag exists, the workflow prepares one paired update and
builds `kernel` and `kernel-headers` on native x86_64 and Arm64 with the same
[build script](../scripts/ci/components/build-component.sh). A recognized
kernel config failure can trigger one retry per architecture. The workflow can
open a draft against the fork's pilot branch; it never publishes RPMs or
boot-tests them. No eligible tag means no builds or draft.

Review the source pin and checksum, the four build outcomes, and any proposed
Kconfig changes.

Edit [the workflow source](../.github/workflows/kernel-update-pilot.md) and run
`gh aw compile kernel-update-pilot` to regenerate the workflow lock.
