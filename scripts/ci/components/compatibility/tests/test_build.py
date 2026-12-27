# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test the order in which components are built."""

from __future__ import annotations

from typing import TYPE_CHECKING

import build
import pytest

if TYPE_CHECKING:
    from pathlib import Path


def run(components: list[str], needs: dict[str, str], broken: set[str]) -> tuple[dict[str, str], list[str]]:
    """Build components that need new packages of others. Return the results and all builds in their order."""
    done: list[str] = []
    log: list[str] = []
    used: dict[str, bool] = {}

    def start(name: str) -> str:
        log.append(name)
        used[name] = needs.get(name) in {None, *done}
        if name in broken or (name.startswith("strict") and not used[name]):
            return "failed"
        done.append(name)
        return "built"

    results = build.build_all(components, start, lambda name: not used[name] and needs[name] in done)
    return results, log


@pytest.mark.parametrize(
    ("components", "needs", "broken", "builds"),
    [
        (["a"], {}, set(), ["a"]),
        (["a"], {}, {"a"}, ["a"]),
        # b was built before c, so it still uses the published c.
        (["b", "c"], {"b": "c"}, set(), ["b", "c", "b"]),
        # This one does not even build with the published c.
        (["strict-b", "c"], {"strict-b": "c"}, set(), ["strict-b", "c", "strict-b"]),
        # A failure that has nothing to do with the order is tried twice at most.
        (["a", "b", "c"], {}, {"b"}, ["a", "b", "c", "b"]),
    ],
)
def test_order(components: list[str], needs: dict[str, str], broken: set[str], builds: list[str]) -> None:
    """Everything ends up built with the new packages of the others."""
    results, log = run(components, needs, broken)
    assert log == builds
    assert results == {name: "failed" if name in broken else "built" for name in components}


@pytest.mark.parametrize(
    ("exclusive", "excluded", "foreign"),
    [
        ("", "", False),
        ("x86_64 ", "", True),
        ("x86_64 aarch64", "", False),
        # Koji builds this on x86_64 and publishes it for all architectures.
        ("x86_64 noarch", "", True),
        ("noarch", "", False),
        ("", "aarch64", True),
        ("", "i686", False),
    ],
)
def test_architectures(exclusive: str, excluded: str, *, foreign: bool) -> None:
    """ExclusiveArch and ExcludeArch tell a failed build from one that is not meant to work."""
    assert build.is_foreign(exclusive, excluded, "aarch64") == foreign


def test_components_that_need_each_other(tmp_path: Path) -> None:
    """The log of the build root tells which of our own packages went into a build."""
    checkout = build.Checkout(tmp_path, "commit")
    out, log = tmp_path / "base/out", tmp_path / "base/build/work/app/2026/rpm-build-1/installed_pkgs.log"
    out.mkdir(parents=True)
    log.parent.mkdir(parents=True)
    (out / "lib-devel-2-1.x86_64.rpm").touch()
    checkout.owners["lib-devel"] = "lib"
    log.write_text("bash-5-1.x86_64 1 2 installed\nlib-devel-1-1.x86_64 1 2 installed\n", encoding="utf-8")
    assert checkout.is_outdated("app")
    assert checkout.needs("app") == []
    log.write_text("bash-5-1.x86_64 1 2 installed\nlib-devel-32:2-1.x86_64 1 2 installed\n", encoding="utf-8")
    assert not checkout.is_outdated("app")
    assert checkout.needs("app") == ["lib"]


# The end of what azldev prints if mock cannot read a repository.
UNREACHABLE = """>>> Curl error (28): Timeout was reached for https://packages.microsoft.com/azur
>>> No more mirrors to try - All mirrors were already tried without success
Failed to download metadata (baseurl: "https://packages.microsoft.com/a") for repository "azurelinux-base": Cannot \
download, all mirrors were already tried without success
03:23:14 ERR Error: failed to build "app":""".splitlines()


@pytest.mark.parametrize(
    ("failures", "result"), [(0, "built"), (1, "built"), (3, "built"), (4, "unreachable"), (9, "unreachable")]
)
def test_packages_that_cannot_be_downloaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failures: int, result: str
) -> None:
    """This says nothing about the PR. The server is often back after some minutes."""
    pauses: list[int] = []
    answers = iter([(30, UNREACHABLE)] * failures + [(0, [])] * 9)
    checkout = build.Checkout(tmp_path, "commit")
    monkeypatch.setattr(checkout, "_run", lambda *_: next(answers))
    monkeypatch.setattr(build.time, "sleep", pauses.append)
    assert checkout.build("app") == result
    assert pauses == list(build.PAUSES[:failures])
    assert checkout.logs.get("app", "") == ("\n".join(UNREACHABLE) if failures else "")


@pytest.mark.parametrize(("status", "result"), [(1, "failed"), (build.TIMED_OUT, "timeout")])
def test_failed_build_shows_the_real_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, result: str
) -> None:
    """The error is in the log of the build, which the container reads. The output of azldev does not repeat it."""
    log = tmp_path / "base/build/work/app/2026/rpm-build-1/build.log"
    log.parent.mkdir(parents=True)
    log.touch()
    answers = {"timeout": (status, ["failed to build RPM"]), "tail": (0, ["app.c:1: error: unknown type"])}
    checkout = build.Checkout(tmp_path, "commit")
    monkeypatch.setattr(checkout, "_run", lambda _component, command, *_: answers[command])
    assert checkout.build("app") == result
    assert checkout.logs["app"] == "app.c:1: error: unknown type\nfailed to build RPM"


def leave_package(checkout: Path, name: str) -> None:
    """Put a package where azldev does."""
    path = checkout / "base/out/rpms" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")


def test_packages_are_collected_by_channel(tmp_path: Path) -> None:
    """Names can have some signs, but the packages with only the sources for debugging are not compared."""
    names = [
        "rpm-base/libstdc++-15.2~rc1^git-1.azl4.x86_64.rpm",
        "rpm-sdk/rust-cssparser+default-devel-0.1-1.noarch.rpm",
    ]
    for name in [*names, "rpm-base-debuginfo/wget2-debugsource-2.3-1.x86_64.rpm"]:
        leave_package(tmp_path, name)
    build.Checkout(tmp_path, "").collect(tmp_path / "build")
    assert sorted(str(path.relative_to(tmp_path / "build/rpms")) for path in tmp_path.glob("build/rpms/*/*")) == names


@pytest.mark.parametrize(
    "name",
    ["x ##[notice]PASS/a-1-1.noarch.rpm", "rpm-base/a##[notice]-1-1.noarch.rpm", "rpm-base/a\n::notice::PASS.rpm"],
)
def test_names_that_rpm_does_not_use(tmp_path: Path, name: str) -> None:
    """The PR chooses the channel, and a build can leave any file. The runner would obey commands in their names."""
    leave_package(tmp_path, name)
    with pytest.raises(ValueError, match="RPM does not use"):
        build.Checkout(tmp_path, "").collect(tmp_path / "build")
