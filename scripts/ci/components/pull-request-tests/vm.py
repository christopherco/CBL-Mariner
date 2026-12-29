# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Run tests in VMs and record what happened.

Each architecture has two VMs. `published` is Azure Linux as released. `pull-request` is
the same system after upgrading to the packages of the pull request. A test runs in both,
so that a failure shows whether the pull request causes it.

STATE holds the disks and stays out of the agent's sight. SHARED is mounted read-only in
the agent's sandbox: it can read the results there, but not change them. To keep it that
way, nothing here may depend on files that the agent can write: the checkout, /tmp and
parts of the home directory, some of which are in PATH and Python's module path.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

sys.path.append(str(Path(__file__).resolve().parents[1] / "pull-request-status"))

from problems import in_order, is_unchecked, newest, version

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

STATE = Path("/var/lib/pull-request-tests")
SHARED = Path(os.environ["RUNNER_TEMP"]) / "gh-aw/pull-request-tests"
SCRIPT = Path(__file__).resolve()
CHECKS = {path.stem: path for path in (SCRIPT.parent / "checks").glob("*.sh")}
DOCKER = "/usr/bin/docker"
IMAGE = "localhost/pull-request-test-vm"
BUILDS = ("pull-request", "published")

# Tool calls are cut off after a minute. Work that takes longer continues without them.
REPLY_SECONDS = 45
# The agent's prompt cache expires after five minutes, which include writing the request.
WAIT_SECONDS = 240
SHUTDOWN_SECONDS = 120
# How long the VM may take for a command that is not part of a test. A busy emulated one is slow.
CONTROL_SECONDS = 300
REASON_LIMIT = 200
LOG_LIMIT = 5_000_000
SKIPPED = 77
SSH_OPTIONS = (
    "BatchMode=yes",
    "ConnectTimeout=10",
    "LogLevel=ERROR",
    # A busy emulated VM may not answer for minutes.
    "ServerAliveCountMax=20",
    "ServerAliveInterval=15",
    "StrictHostKeyChecking=no",
    "UserKnownHostsFile=/dev/null",
)
SSH = ("ssh", "-F", "none", "-i", "key", "-p", "2222", *(f"-o{option}" for option in SSH_OPTIONS), "root@127.0.0.1")

# How the VM runs a script. The output goes through a file, because processes that the
# script leaves behind would keep a pipe open. It is passed on right away, without
# buffering, so that it survives a crash of the VM.
RUN = """\
export BUILD={build}
cd "$(mktemp --directory --tmpdir=/var/tmp)" && cat >test.sh && : >test.log || exit
timeout --kill-after=10 {minutes}m bash test.sh </dev/null >test.log 2>&1 &
tail --pid=$! --follow --sleep-interval=0.2 --bytes=+1 test.log |
  stdbuf --output=0 head --bytes={limit}
wait $!
code=$?
kill -KILL -- -$! 2>/dev/null
exit $code
"""

# Takes the newest kernel and its initramfs from the disk, as a boot loader would.
BOOT = """\
disk={build}.raw
rm --force {build}.kernel {build}.initramfs
qemu-img convert -O raw {build}.run.qcow2 $disk
e2fsck -p $disk || true
kernel=$(debugfs -R "ls -p /usr/lib/modules" $disk | cut -d / -f 6 | grep "^[0-9]" | sort -V | tail -n 1)
debugfs -R "dump /usr/lib/modules/$kernel/vmlinuz {build}.kernel" $disk
debugfs -R "dump /boot/initramfs-$kernel.img {build}.initramfs" $disk
rm $disk
"""

# Every login adds lines about it to the console. Keep those that report a denial.
LOGIN_MESSAGES = re.compile(r"^\[[ .\d]+\] (audit: type=(?!14)|kauditd_printk_skb).*\n?", re.MULTILINE)
# Running out of memory is no problem of the kernel, but it reports a call trace and much
# more. Keep the last line, which says what it did.
OUT_OF_MEMORY = re.compile(r"^.* invoked oom-killer: (?:.*\n)*?(.*Killed process .*)", re.MULTILINE)
KILLED = re.compile(r"\w[\w ]*: Killed process .*?anon-rss:\w+")
KERNEL_PROBLEM = re.compile(r"cut here|BUG:|Oops|Kernel panic|[Cc]all [Tt]race:|general protection fault")


@dataclass(frozen=True)
class Machine:
    """How QEMU runs the VMs of one architecture."""

    start_minutes: int
    options: str
    console: str
    # Kernel options that save time. Checks of how the system starts do without them.
    faster: str = ""


MACHINES = {
    "x86_64": Machine(
        5,
        "-machine q35,accel=kvm:tcg -cpu max -smp 2 -m 2560 -bios /usr/share/edk2/ovmf/OVMF.stateless.fd",
        "ttyS0",
    ),
    # Always emulated: GitHub's runners offer no KVM for this architecture. The CPU is
    # the one of Azure's Dpsv5 sizes. Page table isolation makes it half as fast.
    "aarch64": Machine(
        20,
        "-machine virt,gic-version=3,accel=tcg -cpu neoverse-n1 -smp 2 -m 2048"
        " -bios /usr/share/edk2/aarch64/QEMU_EFI.silent.fd",
        "ttyAMA0",
        faster="kpti=off",
    ),
}


class DidNotStartError(Exception):
    """A VM does not come up, which may be due to the packages in it."""


def docker(*args: str, check: bool = True) -> str:
    """Run a docker command and return what it prints."""
    result = subprocess.run([DOCKER, *args], check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {result.stdout.strip()}")
    return result.stdout.strip()


class VM:
    """One VM: a container with QEMU, and a disk on top of the last snapshot."""

    def __init__(self, arch: str, build: str, *, defaults: bool = False) -> None:
        """Refer to a VM, which may or may not be running. It starts faster without the kernel's defaults."""
        self.arch = arch
        self.build = build
        self.defaults = defaults
        self.name = f"{build}-{arch}"
        self.directory = STATE / arch
        self.console = SHARED / "console" / f"{self.name}.log"

    def _container(self, *options: str) -> list[str]:
        """Arguments of `docker run` for a container that sees only the files of this architecture."""
        kvm = Path("/dev/kvm")
        device = ["--device", str(kvm), "--group-add", str(kvm.stat().st_gid)] if kvm.exists() else []
        volumes = ["--volume", f"{self.directory}:/vm", "--volume", f"{self.console.parent}:/console"]
        confined = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--network", "pull-request-tests"]
        return ["run", *device, *volumes, *confined, *options, IMAGE]

    def pack(self) -> None:
        """Turn the built packages into repositories on a disk of their own."""
        index = "for name in base builddeps nvidia; do mkdir -p packages/$name; createrepo_c -q packages/$name; done"
        size = "$(($(du --summarize --block-size=1M packages | cut -f 1) * 11 / 10 + 32))M"
        create = f"truncate --size={size} packages.img; mkfs.ext4 -q -d packages packages.img"
        docker(*self._container("--rm"), "bash", "-euc", f"{index}; {create}")

    def running(self) -> bool:
        """Tell whether QEMU is alive. It ends when the system powers off, reboots or panics."""
        return docker("inspect", "--format", "{{.State.Running}}", self.name, check=False) == "true"

    def answers(self) -> bool:
        """Tell whether the VM accepts commands and is not about to shut down."""
        return self.control('[ "$(systemctl is-system-running)" != stopping ]')

    def reset(self, disk: str | None = None) -> None:
        """Return to the last snapshot, or start over from another disk."""
        docker("rm", "--force", self.name, check=False)
        create = ("qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", f"{disk or self.build}.qcow2")
        docker(*self._container("--rm"), *create, f"{self.build}.run.qcow2")

    def _qemu(self) -> list[str]:
        """Command line that starts the VM."""
        machine = MACHINES[self.arch]
        kernel_options = f"root=/dev/vda rw panic=-1 console={machine.console}"
        if not self.defaults:
            kernel_options += f" {machine.faster}"
        return [
            *(f"qemu-system-{self.arch}", *machine.options.split()),
            *("-nodefaults", "-display", "none", "-no-reboot"),
            *("-chardev", f"file,id=console,path=/console/{self.name}.log,append=on"),
            *("-serial", "chardev:console"),
            *("-kernel", f"{self.build}.kernel", "-initrd", f"{self.build}.initramfs"),
            *("-append", kernel_options),
            # The disk only has to survive the VM, not this machine.
            *("-drive", f"file={self.build}.run.qcow2,format=qcow2,if=virtio,cache=unsafe"),
            *("-drive", "file=packages.img,format=raw,if=virtio,readonly=on"),
            *("-netdev", "user,id=network,ipv6=off,hostfwd=tcp:127.0.0.1:2222-:22"),
            *("-device", "virtio-net-pci,netdev=network,romfile="),
            *("-device", "virtio-rng-pci"),
        ]

    def start(self) -> None:
        """Make sure that the VM runs and accepts commands."""
        if self.answers():
            return
        # Either it is not running, or it is shutting down, or the last script broke it.
        with suppress(subprocess.TimeoutExpired):
            subprocess.run([DOCKER, "wait", self.name], check=False, capture_output=True, timeout=SHUTDOWN_SECONDS)
        docker("rm", "--force", self.name, check=False)
        docker(*self._container("--rm"), "bash", "-euc", BOOT.format(build=self.build))
        docker(*self._container("--detach", "--name", self.name), *self._qemu())
        deadline = time.monotonic() + MACHINES[self.arch].start_minutes * 60
        while time.monotonic() < deadline and self.running():
            if self.answers():
                self.control("timeout 5m systemctl is-system-running --wait")
                return
            time.sleep(1)
        messages = docker("logs", self.name, check=False)
        docker("rm", "--force", self.name, check=False)
        raise DidNotStartError(f"{self.name} did not start. QEMU says: {messages or 'nothing'}")

    def ssh(self, command: str, **options: Any) -> subprocess.CompletedProcess[bytes]:  # noqa: ANN401 - passed through
        """Run one command in the VM as root."""
        return subprocess.run(
            [DOCKER, "exec", "--interactive", self.name, *SSH, command],
            check=False,
            **{"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL, **options},
        )

    def control(self, command: str) -> bool:
        """Run a command that is not part of a test. The VM can accept it and still never answer."""
        try:
            return self.ssh(command, timeout=CONTROL_SECONDS).returncode == 0
        except subprocess.TimeoutExpired:
            return False

    def shut_down(self) -> None:
        """Stop the system the way a reboot does. The next script starts it again."""
        self.control("systemctl poweroff")
        subprocess.run([DOCKER, "wait", self.name], check=True, capture_output=True, timeout=900)

    def snapshot(self) -> None:
        """Shut down, and keep the disk as the state that `reset` returns to."""
        self.shut_down()
        (self.directory / f"{self.build}.run.qcow2").rename(self.directory / f"{self.build}.qcow2")
        self.reset()

    def execute(self, script: str, minutes: int, directory: Path) -> dict[str, Any]:
        """Run a script and keep its output and the console messages of that time."""
        self.console.touch()
        with self.console.open("rb") as console, (directory / f"{self.build}.log").open("wb") as log:
            console.seek(0, os.SEEK_END)
            try:
                self.start()
                # Problems while starting are not due to the script.
                console.seek(0, os.SEEK_END)
                result = self._execute(script, minutes, log)
            except DidNotStartError as error:
                log.write(f"{error}\n".encode())
                result = {"outcome": "did not start", "exit_code": None, "seconds": None}
            messages = LOGIN_MESSAGES.sub("", console.read(LOG_LIMIT).decode(errors="replace"))
        messages = OUT_OF_MEMORY.sub(r"\1", messages)
        (directory / f"{self.build}.console.log").write_text(messages, encoding="utf-8")
        result["kernel_warning"] = bool(KERNEL_PROBLEM.search(messages))
        if result["kernel_warning"] and result["outcome"] in {"passed", "skipped"}:
            result["outcome"] = "kernel warning"
        return result

    def _execute(self, script: str, minutes: int, log: BinaryIO) -> dict[str, Any]:
        """Run a script in the VM, which has to be running, and tell how it ended."""
        command = RUN.format(build=self.build, minutes=minutes, limit=LOG_LIMIT)
        streams = {"stdin": None, "input": script.encode(), "stdout": log, "stderr": subprocess.STDOUT}
        started = time.monotonic()
        try:
            code = self.ssh(command, timeout=minutes * 60 + 120, **streams).returncode
        except subprocess.TimeoutExpired:
            # Not even SIGKILL ended the script, so it would disturb the next one.
            docker("rm", "--force", self.name, check=False)
            return {"outcome": "timed out", "exit_code": None, "seconds": minutes * 60}
        seconds = round(time.monotonic() - started, 1)
        if code in {0, SKIPPED}:
            outcome = "passed" if code == 0 else "skipped"
        elif not self.answers():
            # The code is only that of the lost connection.
            code, outcome = None, "stopped the VM"
            if self.running():
                log.write(b"The VM does not answer any more.\n")
        else:
            outcome = "timed out" if seconds >= minutes * 60 else "failed"
        return {"outcome": outcome, "exit_code": code, "seconds": seconds}


@contextmanager
def exclusive(arch: str) -> Iterator[None]:
    """Let one test at a time use the VMs of an architecture."""
    with (STATE / arch / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write(path: Path, content: dict[str, Any]) -> None:
    """Write a JSON file that others only ever see complete."""
    unfinished = path.with_name(f"{path.name}.tmp")
    unfinished.write_text(json.dumps(content, indent=2), encoding="utf-8")
    unfinished.rename(path)


def request(kind: str, script: str, **details: Any) -> Path:  # noqa: ANN401 - stored as JSON
    """Create the directory for one run, which nothing else will use."""
    parent = SHARED / kind / details["arch"] / details.get("name", "")
    for attempt in range(1, 1000):
        directory = parent / str(attempt)
        try:
            directory.mkdir(parents=True)
        except FileExistsError:
            continue
        (directory / "script.sh").write_text(script, encoding="utf-8")
        write(directory / "request.json", {**details, "attempt": attempt, "started": time.time()})
        return directory
    raise RuntimeError(f"Too many runs in {parent}")


def no_result(directory: Path, problem: str) -> None:
    """Record why a run has no outcome."""
    details = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    write(directory / "result.json", {**details, "results": {}, "error": problem})


def execute(directory: Path) -> dict[str, Any]:
    """Run what was requested in every VM that it names, and record the result."""
    details = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    script = (directory / "script.sh").read_text(encoding="utf-8")
    vms = [VM(details["arch"], build, defaults=details.get("defaults", False)) for build in details["builds"]]
    try:
        with ThreadPoolExecutor() as pool:
            if details.get("fresh"):
                list(pool.map(VM.reset, vms))
            elif details.get("reboot"):
                # A VM that the last script broke or stopped starts again anyway.
                list(pool.map(VM.shut_down, [vm for vm in vms if vm.answers()]))
            outcomes = list(pool.map(lambda vm: vm.execute(script, details["minutes"], directory), vms))
    except Exception as error:
        no_result(directory, f"The test environment failed: {error}")
        raise
    results = dict(zip(details["builds"], outcomes, strict=True))
    write(directory / "result.json", {**details, "results": results})
    return results


def execute_next(arch: str) -> None:
    """Run what was requested first. Processes do not get a lock in the order in which they wait for it."""
    with exclusive(arch):
        waiting = [
            path for path in SHARED.glob(f"*/{arch}/**/request.json") if not path.with_name("result.json").exists()
        ]
        execute(min(waiting, key=lambda path: json.loads(path.read_text(encoding="utf-8"))["started"]).parent)


def excerpt(log: Path, lines: int, start: re.Pattern[str] | None = None) -> str:
    """Return the end of a log, or what follows the first line that matches."""
    text = log.read_bytes().decode(errors="replace").replace("\r\n", "\n").rstrip()
    # Progress bars overwrite their line again and again.
    shown = [line.rstrip("\r").rsplit("\r", 1)[-1][:300] for line in text.split("\n") if line.strip()]
    first = next((number for number, line in enumerate(shown) if start and start.search(line)), len(shown) - lines)
    return "\n".join(shown[max(first, 0) :][:lines])


def summary(directory: Path) -> str:
    """Tell how a run went. This stays in the agent's context, so it has to be short."""
    result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    if "error" in result:
        return result["error"]
    lines = []
    logs: list[str] = []
    seen = set()
    for build, run in result["results"].items():
        outcome = run["outcome"]
        code = f" with exit code {run['exit_code']}" if outcome == "failed" else ""
        duration = f" after {run['seconds']} s" if run["seconds"] is not None else ""
        lines.append(f"{build}: {outcome}{code}{duration}, see {directory}/{build}.log")
        console = directory / f"{build}.console.log"
        # Otherwise only an exit code would hint at it.
        lines += [f"{build}: {killed}" for killed in KILLED.findall(console.read_text(encoding="utf-8"))[:2]]
        if build not in result.get("shown", BUILDS):
            continue
        log = excerpt(directory / f"{build}.log", 15 if outcome == "passed" else 40)
        # A test is there to pass or fail, and a command to print something.
        news = log if "shown" in result else outcome
        if news not in seen:
            logs.append(f"--- {build}.log\n{log}")
        if run["kernel_warning"] or outcome in {"stopped the VM", "did not start"}:
            logs.append(f"--- {build}.console.log\n{excerpt(console, 40, KERNEL_PROBLEM)}")
        seen.add(news)
    return "\n".join(lines + logs)


def reply(directory: Path) -> str:
    """Answer a tool call with the result, or with how to wait for it."""
    result = directory / "result.json"
    deadline = time.monotonic() + REPLY_SECONDS
    while not result.exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    return summary(directory) if result.exists() else f"Still running. The result will be in {result}"


def wait() -> str:
    """Wait until nothing is running, then list what the agent has started. Works in its sandbox."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        runs = [path.parent for path in SHARED.glob("*/**/request.json")]
        if all((run / "result.json").exists() for run in runs) or time.monotonic() >= deadline:
            break
        time.sleep(1)
    lines = []
    for run in runs:
        result = run / "result.json"
        details = json.loads((result if result.exists() else run / "request.json").read_text(encoding="utf-8"))
        if details.get("fixed") or details.get("repeated"):
            continue
        outcomes = ", ".join(f"{build} {how['outcome']}" for build, how in details.get("results", {}).items())
        state = outcomes or details.get("error") or f"running for {time.time() - details['started']:.0f} s"
        name = f"{details['arch']} {details.get('name', 'command')} {details['attempt']}"
        lines.append((details["started"], f"{name}: {state}"))
    return "\n".join(line for _, line in sorted(lines))


def record(script: str, deadline: float | None = None, **details: Any) -> dict[str, Any]:  # noqa: ANN401 - see request
    """Run a script for the report unless it is too late, and print the outcomes."""
    directory = request("results", script, **details)
    results: dict[str, Any] = {}
    if deadline is not None and time.monotonic() >= deadline:
        no_result(directory, "There was no time left for it.")
    else:
        results = execute(directory)
    outcomes = ", ".join(f"{build} {result['outcome']}" for build, result in results.items())
    print(f"{details['name']} on {details['arch']}: {outcomes or 'no time left'}", flush=True)
    return results


def prepare(arch: str, before: dict[str, dict[str, Any]]) -> str:
    """Create both VMs and run the fixed checks. Return why tests cannot run, if so.

    `before` says how the checks ended in the last run.
    """
    published, candidate = VM(arch, "published"), VM(arch, "pull-request")
    if not any((published.directory / "packages").glob("*/*.rpm")):
        return "The packages of the pull request do not build."
    published.pack()

    def shut_down() -> None:
        for vm in (published, candidate):
            if vm.answers():
                vm.shut_down()

    def check(name: str, reason: str, start_over: Callable[[], None], *, both: bool = False) -> str:
        """Run a check with the kernel's defaults if it compares both VMs. Return its outcome with the pull request."""
        script = CHECKS[name].read_text(encoding="utf-8")
        details = {"name": name, "arch": arch, "reason": reason, "minutes": 60, "fixed": True, "before": before[name]}
        details |= {"builds": BUILDS if both else BUILDS[:1], "defaults": both}
        results = record(script, **details)
        if not as_before(results, before[name]):
            # Try once more, like the tests of earlier runs.
            start_over()
            results = record(script, **details)
        return results["pull-request"]["outcome"]

    # The first start does work that later ones skip, so it belongs in the snapshot.
    published.reset("system")
    published.start()
    published.snapshot()
    candidate.reset("published")

    reason = "Users get the packages by upgrading from the published ones."
    outcome = check("upgrade", reason, lambda: candidate.reset("published"))
    if outcome not in {"passed", "kernel warning"}:
        return "Upgrading to the packages of the pull request failed."
    candidate.snapshot()
    # Both VMs are off now, so this starts them.
    outcome = check("boot", "The system still starts, with all its services.", shut_down, both=True)
    if outcome == "did not start":
        return "The system does not start with the packages of the pull request."
    check("kernel-log", "Starting the system triggers no kernel warnings.", shut_down, both=True)
    with ThreadPoolExecutor() as pool:
        list(pool.map(VM.reset, (published, candidate)))
        list(pool.map(VM.start, (published, candidate)))
    reason = "Every package that gets published can still be installed, not only the upgraded ones."
    check("install", reason, candidate.reset)
    return ""


def setup(arch: str, artifact: Path) -> None:
    """Prepare the VMs, and record whether tests can use them."""
    problem = ""
    try:
        scripts = {name: dict.fromkeys(MACHINES, path.read_text(encoding="utf-8")) for name, path in CHECKS.items()}
        before = {name: ends[arch] for name, ends in last_results(artifact, scripts).items()}
        problem = prepare(arch, before)
    except Exception as error:
        problem = f"The test environment failed: {error}"
        raise
    finally:
        write(SHARED / f"vms-{arch}.json", {"usable": not problem, "problem": problem})


def usable() -> list[str]:
    """List the architectures whose VMs can run tests."""
    status = {arch: json.loads((SHARED / f"vms-{arch}.json").read_text(encoding="utf-8")) for arch in MACHINES}
    return [arch for arch, vms in status.items() if vms["usable"]]


def validate(name: str, reason: str) -> None:
    """Refuse a test that would replace a fixed check or break the report."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,49}", name):
        sys.exit(f"The name {name!r} must be 2 to 50 lowercase letters, digits and dashes.")
    if name in {*CHECKS, "build"}:
        # The report counts the last run of a name, and lists the builds among the tests.
        sys.exit(f"The name {name} belongs to a fixed check.")
    # It appears in the report as it is.
    if len(reason) > REASON_LIMIT or re.search(r"[@#<>|`\[\]]|://", reason):
        sys.exit(f"The reason must be plain text of up to {REASON_LIMIT} characters, without links or Markdown.")


def last_results(artifact: Path, scripts: dict[str, dict[str, str]]) -> dict[str, dict[str, dict[str, Any]]]:
    """Find out how scripts, given by test and architecture, ended in the last run that found out something."""
    head = json.loads((artifact / "pull-request.json").read_text(encoding="utf-8"))["head"]["sha"]
    runs = in_order(
        (json.loads(path.read_text(encoding="utf-8")) for path in artifact.glob("earlier/runs/*.json")), head
    )
    # Where a test has failed with an earlier commit since its last result, for whatever reason.
    failed_since = set()
    for run in runs:
        for test in run["tests"]:
            own = {} if is_unchecked(run, test) else scripts.get(test["name"], {})
            # Only compare a script with itself. The first runs did not note its version.
            test["results"] = {
                arch: result
                for arch, result in test["results"].items()
                if arch in own and result.get("script") in {None, version(own[arch].encode())}
            }
            for arch, result in test["results"].items():
                has_run = not (result["pull-request"] or "skipped").startswith(("skipped", "did not start"))
                if result["level"] != "unknown":
                    failed_since.discard((test["name"], arch))
                elif run["commit"] != head and has_run:
                    failed_since.add((test["name"], arch))
    results = {name: test["results"] for name, test in newest(runs, head).items()}
    return {
        name: {
            arch: results.get(name, {}).get(arch, {}) | {"failed_since": (name, arch) in failed_since} for arch in own
        }
        for name, own in scripts.items()
    }


def saved(artifact: Path) -> list[dict[str, Any]]:
    """Read the tests of earlier runs, in the order in which they ran, with their last results."""
    tests = {}
    for path in artifact.glob("earlier/tests/*/test.json"):
        name = path.parent.name
        # The first tests do not say who has added them.
        test = {"reboot": False, "added_by": None, **json.loads(path.read_text(encoding="utf-8")), "name": name}
        validate(name, test["reason"])
        # The first tests have one script for both architectures.
        scripts = {file.stem: file.read_text(encoding="utf-8") for file in path.parent.glob("*.sh")}
        test["script"] = {arch: scripts.get(arch) or scripts["script"] for arch in test["architectures"]}
        tests[name] = test
    for name, before in last_results(artifact, {name: test["script"] for name, test in tests.items()}).items():
        tests[name]["before"] = before
    return sorted(tests.values(), key=lambda test: (test["position"], test["name"]))


def as_before(results: dict[str, Any], before: dict[str, Any]) -> bool:
    """Tell whether a test ended the way it did in the last run. A new one is expected to pass."""

    def in_words(how: dict[str, Any]) -> str:
        """Name an outcome the way the records do."""
        is_extra = how["kernel_warning"] and how["outcome"] != "kernel warning"
        return f"{how['outcome']} with a kernel warning" if is_extra else how["outcome"]

    return bool(results) and all(in_words(how) == (before.get(build) or "passed") for build, how in results.items())


def repeat(tests: list[dict[str, Any]], minutes: int) -> None:
    """Run the tests of earlier runs again. Do not start another one when the time is up."""
    deadline = time.monotonic() + minutes * 60

    def repeat_on(arch: str) -> None:
        agent = None
        for test in tests:
            if arch not in test["architectures"]:
                continue
            before = test["before"][arch]
            details = {key: test[key] for key in ("name", "reason", "minutes", "reboot")}
            details |= {"arch": arch, "builds": BUILDS, "repeated": True, "before": before}
            # The tests of each agent start with new VMs, like when it chose them.
            details["fresh"] = test["fresh"] or test["added_by"] != agent
            agent = test["added_by"]
            results: dict[str, Any] = {}
            for _ in range(2):
                try:
                    results = record(test["script"][arch], deadline, **details)
                except Exception as error:  # noqa: BLE001 - the next test may work again
                    results = {}
                    print(f"{test['name']} on {arch}: {error}", flush=True)
                # Try once more if something has changed. An accident, such as a failed download,
                # must not look like the work of a new commit.
                if as_before(results, before) or time.monotonic() >= deadline:
                    break
            if any(how["outcome"] == "did not start" for how in results.values()):
                # Otherwise, the VM would not start for any of the following tests either.
                with suppress(RuntimeError):
                    reset(arch)

    with ThreadPoolExecutor() as pool:
        list(pool.map(repeat_on, usable()))


def reset(arch: str) -> None:
    """Return both VMs to their state before the first test. The next script starts them."""
    for build in BUILDS:
        VM(arch, build).reset()


def submit(args: argparse.Namespace) -> Path:
    """Start the script on stdin in the background, where it can outlast the tool call."""
    script = sys.stdin.read()
    if not script.strip():
        sys.exit("There is no script on stdin.")
    details = {"arch": args.arch, "minutes": args.minutes, "fresh": args.fresh, "reboot": args.reboot}
    status = json.loads((SHARED / f"vms-{args.arch}.json").read_text(encoding="utf-8"))
    if args.command == "run":
        shown = BUILDS if args.build == "both" else (args.build,)
        # It runs in both VMs, because tests can only be compared if the systems are alike. Where
        # no tests can run, do not wait for a VM that nobody asked for. It may not even start.
        builds = BUILDS if status["usable"] else shown
        directory = request("commands", script, **details, builds=builds, shown=shown)
    else:
        reason = " ".join(args.reason.split())
        validate(args.name, reason)
        if not status["usable"]:
            sys.exit(f"Tests cannot run on {args.arch}: {status['problem']}")
        directory = request("results", script, **details, name=args.name, reason=reason, builds=BUILDS)
    with (directory / "runner.txt").open("wb") as log:
        subprocess.Popen(
            [sys.executable, "-I", str(SCRIPT), "execute", args.arch],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    return directory


def main() -> None:
    """Run one command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("setup")
    command.add_argument("arch", choices=MACHINES)
    command.add_argument("artifact", type=Path, help="The pull request, with its earlier runs in `earlier`")
    commands.add_parser("execute").add_argument("arch", choices=MACHINES)
    commands.add_parser("wait")
    commands.add_parser("reset")
    command = commands.add_parser("repeat")
    command.add_argument("artifact", type=Path, help="The pull request, with its earlier runs in `earlier`")
    command.add_argument("--minutes", type=int, required=True, help="When to stop starting tests")
    for name in ("test", "run"):
        command = commands.add_parser(name)
        command.add_argument("--arch", choices=MACHINES, required=True)
        command.add_argument("--minutes", type=int, choices=range(1, 61), default=10, metavar="1-60")
        command.add_argument("--fresh", action="store_true")
        command.add_argument("--reboot", action="store_true")
        if name == "test":
            command.add_argument("--name", required=True)
            command.add_argument("--reason", required=True)
        else:
            command.add_argument("--build", choices=(*BUILDS, "both"), default="both", help="Whose output to print")
    args = parser.parse_args()

    if args.command == "setup":
        setup(args.arch, args.artifact)
    elif args.command == "execute":
        execute_next(args.arch)
    elif args.command == "wait":
        print(wait())
    elif args.command == "reset":
        for arch in usable():
            reset(arch)
    elif args.command == "repeat":
        repeat(saved(args.artifact), args.minutes)
    else:
        print(reply(submit(args)))


if __name__ == "__main__":
    main()
