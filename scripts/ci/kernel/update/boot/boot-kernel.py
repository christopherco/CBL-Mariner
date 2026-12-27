# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Boot the kernel RPMs of one build in QEMU, and record whether the kernel booted."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Sequence

KVM_GET_API_VERSION, KVM_CREATE_VM, KVM_API_VERSION = 0xAE00, 0xAE01, 12
# A healthy boot takes seconds with KVM and minutes when QEMU emulates the CPU.
TIME_LIMITS = {"kvm": 600, "tcg": 1200}
PACKAGES = ("kernel-core", "kernel-modules-core", "kernel-modules", "kernel-modules-extra", "kernel-modules-internal")
# Built as a module on both architectures. It needs no hardware, so it loads in any virtual machine.
HARMLESS_MODULE = "dummy"
NOT_COPIED = {".dockerenv", "dev", "guest", "output", "proc", "rpms", "run", "sys", "tmp"}
COLOR = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
MODULE_ENDS = re.compile(r"kernel-boot-test: ((?:loaded|no hardware for) [\w-]+)")
# The console is read while it is written, so only a complete line has the whole reason.
CHECK_FAILED = re.compile(r"kernel-boot-test: FAILED: ([\w .,:/+-]{1,200}).*\n")
FATAL_MESSAGES = {
    "Kernel panic - not syncing": "the kernel panicked",
    "Reached target emergency.target": "it ended in emergency mode",
}


class Machine(NamedTuple):
    """What QEMU needs to emulate a UEFI machine of one architecture."""

    emulator: str
    model: str
    firmware: str
    variables: str
    console: str


MACHINES = {
    "x86_64": Machine(
        "qemu-system-x86_64",
        "q35",
        "/usr/share/edk2/ovmf/OVMF_CODE.fd",
        "/usr/share/edk2/ovmf/OVMF_VARS.fd",
        "ttyS0",
    ),
    "aarch64": Machine(
        "qemu-system-aarch64",
        "virt",
        "/usr/share/edk2/aarch64/QEMU_EFI-silent-pflash.raw",
        "/usr/share/edk2/aarch64/vars-template-pflash.raw",
        "ttyAMA0",
    ),
}


class Result(NamedTuple):
    """What the finalizer reads from boot.json. The outcome is booted, failed or not-tested."""

    outcome: str
    reason: str = ""
    release: str = ""
    accelerator: str = ""
    seconds: int = 0
    modules: Sequence[str] = ()


def run(*command: str | Path, cwd: Path | None = None) -> str:
    """Run a command that the test itself needs, and return its output."""
    done = subprocess.run(command, cwd=cwd, check=False, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"{Path(command[0]).name} failed: {(done.stderr or done.stdout).strip()[-300:]}")
    return done.stdout


def kvm_works() -> bool:
    """Create a virtual machine with KVM, because the device can exist without working."""
    try:
        device = os.open("/dev/kvm", os.O_RDWR | os.O_CLOEXEC)
        try:
            version = fcntl.ioctl(device, KVM_GET_API_VERSION)
            os.close(fcntl.ioctl(device, KVM_CREATE_VM, 0))
        finally:
            os.close(device)
    except OSError:
        return False
    return version == KVM_API_VERSION


def built_package(rpms: Path, name: str) -> Path:
    """Find the one RPM of this name that the build produced."""
    found = list(rpms.rglob(f"{name}-[0-9]*.{platform.machine()}.rpm"))
    if len(found) != 1:
        raise LookupError(f"the build has {len(found)} {name} packages instead of one")
    return found[0]


def modules_of(symbol: str, makefiles: str) -> list[str]:
    """Name the modules that a kernel tree can build for one Kconfig option."""
    rules = re.findall(rf"(?m)^obj-\$\(CONFIG_{symbol}\)\s*[+:]?=([^#\n]*)", makefiles)
    return [item.removesuffix(".o") for rule in rules for item in rule.split() if item.endswith(".o")]


def repaired_modules(permutation: Path, rpms: Path) -> dict[str, list[str]]:
    """Name the possible modules of every driver that a Kconfig repair turned into a module."""
    changes = json.loads(permutation.read_text())["changes"]
    symbols = [row["symbol"] for row in changes if row["after"].endswith("=m") and not row["before"].endswith("=m")]
    if not symbols:
        return {}
    with tempfile.TemporaryDirectory() as scratch:
        # kernel-devel holds the Makefiles of exactly the tree that was built.
        extract = 'rpm2cpio "$0" | cpio --extract --quiet --make-directories "*/Makefile" "*/Kbuild"'
        run("bash", "-o", "pipefail", "-c", extract, built_package(rpms, "kernel-devel"), cwd=Path(scratch))
        makefiles = "\n".join(path.read_text(errors="replace") for path in Path(scratch).rglob("*") if path.is_file())
    return {symbol: modules_of(symbol, makefiles) for symbol in symbols}


def installed_modules(release: str) -> set[str]:
    """Name every module that is installed for one kernel."""
    return {path.name.partition(".")[0] for path in Path("/lib/modules", release).rglob("*.ko*")}


def make_disk(disk: Path) -> None:
    """Copy this container's own root filesystem, now with the built kernel, to a bootable disk."""
    guest = Path("/guest")
    guest.mkdir()
    run("cp", "-ax", *(path for path in Path("/").iterdir() if path.name not in NOT_COPIED), guest)
    for name in ("dev", "proc", "run", "sys", "tmp"):
        (guest / name).mkdir()
    # Without an ID, systemd treats this as a first boot and asks questions on the console.
    (guest / "etc" / "machine-id").write_text(f"{os.urandom(16).hex()}\n")
    for name in ("etc", "var"):  # Skips services that only rebuild caches, slowly if the CPU is emulated.
        (guest / name / ".updated").touch()
    run("truncate", "--size", "4G", disk)
    run("mkfs.ext4", "-q", "-d", guest, disk)


def make_initramfs(release: str) -> Path:
    """Build an initramfs that does not depend on this machine."""
    initramfs = Path("/var/tmp", f"{release}.img")  # noqa: S108 - private to this container
    if not initramfs.exists():  # The released kernel can be the one that was tested, and dracut never overwrites.
        run("dracut", "--no-hostonly", "--kver", release, initramfs)
    return initramfs


def problem_on(console: str) -> str:
    """Find a message that makes waiting any longer pointless. systemd colors the names inside its messages."""
    console = COLOR.sub("", console)
    if failed := CHECK_FAILED.search(console):
        return failed[1].strip()
    return next((problem for message, problem in FATAL_MESSAGES.items() if message in console), "")


def boot(release: str, initramfs: Path, modules: Sequence[str], disk: Path, log: Path) -> str:
    """Boot one installed kernel through UEFI. Return what went wrong, or nothing."""
    machine = MACHINES[platform.machine()]
    accelerator = "kvm" if kvm_works() else "tcg"
    with tempfile.TemporaryDirectory() as scratch:
        arguments = (
            f"root=/dev/vda rw console={machine.console} oops=panic panic=-1 rd.shell=0 audit=0 "
            # The time limit below ends a hang. A slow emulated machine must not fail before that.
            "systemd.default_timeout_start_sec=600 systemd.default_device_timeout_sec=600 "
            f"kernel_boot_test.release={release} kernel_boot_test.modules={','.join(modules)}"
        )
        command = [
            *(machine.emulator, "-machine", machine.model, "-accel", accelerator, "-cpu", "max"),
            *("-smp", str(min(4, os.cpu_count() or 1)), "-m", "2048", "-nodefaults", "-display", "none", "-no-reboot"),
            *("-drive", f"if=pflash,format=raw,readonly=on,file={machine.firmware}"),
            *("-drive", f"if=pflash,format=raw,file={shutil.copy(machine.variables, scratch)}"),
            *("-kernel", f"/lib/modules/{release}/vmlinuz", "-initrd", str(initramfs), "-append", arguments),
            *("-drive", f"if=virtio,format=raw,snapshot=on,file={disk}", "-serial", f"file:{log}"),
        ]
        log.write_text("")
        deadline = time.monotonic() + TIME_LIMITS[accelerator]
        problem = ""
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as emulator:
            while emulator.poll() is None and not problem:
                time.sleep(0.5)
                problem = problem_on(log.read_text(errors="replace"))
                if time.monotonic() > deadline:
                    problem = problem or f"it did not finish within {TIME_LIMITS[accelerator]} seconds"
            emulator.kill()
            errors = emulator.communicate()[1].strip()
    console = log.read_text(errors="replace")
    if problem := problem or problem_on(console):
        return problem
    if "kernel-boot-test: passed" not in console:
        return "the virtual machine stopped before the checks ended" + (f": {errors[-150:]}" if errors else "")
    return "" if "reboot: Power down" in console else "it did not shut down cleanly"


def boot_released(release: str, disk: Path, log: Path) -> str:
    """Boot the released kernel in the same way. Return why it does not boot either, or nothing."""
    try:
        return boot(release, make_initramfs(release), [HARMLESS_MODULE], disk, log)
    except (OSError, RuntimeError) as exc:
        return str(exc)


def test_kernel(rpms: Path, output: Path) -> Result:
    """Install the built RPMs next to the released kernel, and boot them."""
    query = ("--queryformat", "%{VERSION}-%{RELEASE}.%{ARCH}")
    released = run("rpm", "--query", *query, "kernel-core")
    release = run("rpm", "--query", *query, "--package", built_package(rpms, "kernel-core"))
    # The released kernel may be newer than the built one, or even be the one that is tested.
    packages = [built_package(rpms, name) for name in PACKAGES]
    run("rpm", "--install", "--oldpackage", "--replacepkgs", "--nosignature", *packages)
    permutation = output / "permutation.json"
    repaired = repaired_modules(permutation, rpms) if permutation.exists() else {}
    # The Makefile of another architecture can name the same option, so only what was really built counts.
    installed = installed_modules(release)
    drivers = {symbol: [name for name in names if name in installed] for symbol, names in repaired.items()}
    disk = Path("/var/tmp/disk.raw")  # noqa: S108 - private to this container
    make_disk(disk)
    initramfs = make_initramfs(release)

    console = output / "boot-console.log"
    start = time.monotonic()
    problem = boot(release, initramfs, [HARMLESS_MODULE, *chain(*drivers.values())], disk, console)
    seconds = round(time.monotonic() - start)
    outcome = "failed" if problem else "booted"
    # The built kernel is only to blame if a released one boots in the same virtual machine.
    if problem and (other := boot_released(released, disk, output / "boot-console-released.log")):
        outcome = "not-tested"
        problem = f"a released kernel does not boot in this test either (built: {problem}, released: {other})"
    ends = MODULE_ENDS.findall(console.read_text(errors="replace"))
    ends += [f"no module found for CONFIG_{symbol}" for symbol, names in drivers.items() if not names]
    return Result(outcome, problem, release, "KVM" if kvm_works() else "CPU emulation", seconds, ends)

def main() -> None:
    """Always leave a result behind. A broken test must not cost a finished build."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rpms", type=Path, default=Path("/rpms"), help="Where the build left its RPMs")
    parser.add_argument("--output", type=Path, default=Path("/output"), help="Result directory of the build")
    args = parser.parse_args()
    try:
        result = test_kernel(args.rpms, args.output)
    except Exception as exc:  # noqa: BLE001 - whatever broke, the outcome is that nothing was tested
        result = Result("not-tested", f"the test itself broke: {exc or type(exc).__name__}")
    (args.output / "boot.json").write_text(json.dumps(result._asdict(), indent=2) + "\n")
    print(json.dumps(result._asdict()))


if __name__ == "__main__":
    main()
