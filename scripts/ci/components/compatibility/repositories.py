# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Read the production repositories of Azure Linux 4.0 as they were at a given time.

The repositories keep every build that was ever published, and their metadata has the build
times. Leaving out the later builds therefore shows what customers could install at any time
in the past. The result is written as local repositories that still point to the original
packages, so that all tools work with the same content.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import createrepo_c as cr  # pyright: ignore[reportMissingImports]  # Native module is absent from the Pyright environment.
import rpm  # pyright: ignore[reportMissingImports]  # Native module is absent from the Pyright environment.
import rpms
from markup import code
from packages import component_of, some_of
from problems import UnfinishedError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

SERVER = "https://packages.microsoft.com/azurelinux/4/prod"
# The publish channels of azldev and the repository that each of them ends up in.
CHANNELS = {"rpm-base": "base", "rpm-sdk": "builddeps", "rpm-nvidia": "nvidia"}
REPOSITORIES = ("base", "builddeps", "cloud-native", "microsoft", "nvidia")
# Other teams publish their own packages in these, and nothing from 4.0 gets there.
SEPARATE = {*REPOSITORIES} - {*CHANNELS.values()}
# What a system has enabled that uses a repository. Images only enable the first three by
# default, so a package in Base that needs one from Build Dependencies is of no use there.
ENABLED = {
    "base": ("base", "cloud-native", "microsoft"),
    "nvidia": ("base", "cloud-native", "microsoft", "nvidia"),
    "builddeps": ("base", "cloud-native", "microsoft", "builddeps"),
}
NAMESPACE = "{http://linux.duke.edu/metadata/repo}"
CURL_OPTIONS = (
    "fail",
    "silent",
    "show-error",
    "location",
    "globoff",
    'proto = "=https"',
    "connect-timeout = 30",
    "speed-limit = 1000",
    "speed-time = 60",
    # The pauses get longer, up to a minute, because the server can be down for a while.
    "retry = 7",
    "retry-all-errors",
)
# How many seconds to wait if that was not enough, or if a file is broken. This is for all downloads together, because
# the server can be down for hours.
PAUSES = [10, 60, 240]
# The numbers that differ if curl says the same about several files.
COUNTS = re.compile(r" (?:after|with|out of|stream) \d+")


@dataclass
class Repository:
    """The packages of one repository: those that existed at the given time, and those that came later."""

    name: str
    url: str
    checksum: str
    packages: list[Any]
    later: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Put what other teams publish into components of its own, even if a source has the name of one of ours.

        No update from 4.0 removes such a package from its repository.
        """
        if self.name in SEPARATE:
            for package in self.packages + self.later:
                package.rpm_sourcerpm = f"{self.name}/{package.rpm_sourcerpm or ''}"


def _fetch(files: list[tuple[str, Path, int]]) -> str:
    """Download files in parallel. If that fails, return what curl says about it."""
    requests = []
    for url, path, size in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        part = [f"range = 0-{size - 1}"] if size else []
        requests.append("\n".join([f'url = "{url}"', f'output = "{path}"', *part, *CURL_OPTIONS]))
    command = ["curl", "--parallel", "--parallel-max", "16", "--config", "-"]
    text = "\nnext\n".join(requests)
    result = subprocess.run(command, input=text, check=False, stderr=subprocess.PIPE, encoding="utf-8")
    if not result.returncode:
        return ""
    messages: dict[str, str] = {}
    for line in filter(None, map(str.strip, result.stderr.splitlines())):
        messages.setdefault(COUNTS.sub("", line), code(line))
    return some_of([*messages.values()], 3) or code(f"curl: exit code {result.returncode}")


def download(files: Iterable[tuple[str, Path, int]], is_good: Callable[[Path], bool]) -> None:
    """Download files, or only so many bytes of each. Fail if one is still missing or broken after some tries."""
    wanted = list(files)
    while wanted:
        problem = _fetch(wanted)
        # Without any content, curl writes no file, but it does not complain about that.
        wanted = [
            (url, path, size)
            for url, path, size in wanted
            if not path.is_file() or path.stat().st_size < size or not is_good(path)
        ]
        if wanted and not PAUSES:
            raise UnfinishedError(f"a download failed, {problem or f'{code(wanted[0][0])} is empty or broken'}")
        if wanted:
            time.sleep(PAUSES.pop(0))


def sha256(path: Path) -> str:
    """Compute the checksum of a file."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _is_higher(new: tuple[str, str, str], old: tuple[str, str, str]) -> bool:
    """Compare two sets of epoch, version and release."""
    return rpm.labelCompare(new, old) > 0


def newest(packages: Iterable[Any], key: Callable[[Any], str] = lambda package: package.name) -> list[Any]:
    """Keep only the package with the highest version for each key, sorted by the key."""
    best: dict[str, tuple[tuple[str, str, str], Any]] = {}
    for package in packages:
        label = (package.epoch or "0", package.version, package.release)
        name = key(package)
        if name not in best or _is_higher(label, best[name][0]):
            best[name] = (label, package)
    return [best[name][1] for name in sorted(best)]


def newest_build(component: str, repositories: Iterable[Repository], *, today: bool = False) -> list[tuple[str, Any]]:
    """Return all packages of the newest build of a component, with the names of their repositories.

    One build can be spread over several repositories. Packages that only an earlier build
    had are left out.
    """
    builds: dict[str, list[tuple[str, Any]]] = {}
    for repository in repositories:
        for package in repository.packages + (repository.later if today else []):
            if component_of(package.rpm_sourcerpm) == component:
                builds.setdefault(package.rpm_sourcerpm, []).append((repository.name, package))
    best, best_label = "", ("0", "", "")
    for source, packages in sorted(builds.items()):
        epoch = max(int(package.epoch or 0) for _, package in packages)
        _, version, release = source.removesuffix(".src.rpm").rsplit("-", 2)
        if not best or _is_higher((str(epoch), version, release), best_label):
            best, best_label = source, (str(epoch), version, release)
    return builds.get(best, [])


def _is_index(path: Path) -> bool:
    """Tell whether a file is the index of a repository."""
    try:
        return ET.parse(path).getroot().tag == f"{NAMESPACE}repomd"  # noqa: S314 - It is from our own server.
    except ET.ParseError:
        return False


def load(name: str, path: str, cache: Path, before: int | None, *, files: bool) -> Repository:
    """Download the metadata of a repository and keep the packages that were built before a time."""
    url, directory = f"{SERVER}/{path}", cache / path
    index = directory / "repomd.xml"
    download([(f"{url}/repodata/repomd.xml", index, 0)], _is_index)
    paths = {}
    for record in ET.parse(index).getroot().iter(f"{NAMESPACE}data"):  # noqa: S314 - It is from our own server.
        kind = record.get("type", "")
        if kind == "primary" or (kind == "filelists" and files):
            location = next(element.get("href", "") for element in record.iter(f"{NAMESPACE}location"))
            paths[kind] = directory / Path(location).name
            checksum = record.findtext(f"{NAMESPACE}checksum")
            download([(f"{url}/{location}", paths[kind], 0)], lambda path, expected=checksum: sha256(path) == expected)
    packages: dict[str, Any] = {}
    cr.xml_parse_primary(str(paths["primary"]), pkgcb=lambda p: packages.update({p.pkgId: p}), do_files=not files)
    if files:
        cr.xml_parse_filelists(str(paths["filelists"]), newpkgcb=lambda key, *_: packages.get(key))
    parts: tuple[list[Any], list[Any]] = ([], [])
    for package in packages.values():
        package.location_base = url
        parts[before is not None and package.time_build >= before].append(package)
    return Repository(name, url, sha256(index), *parts)


def write(packages: list[Any], directory: Path) -> None:
    """Write packages as the metadata of a local repository."""
    data = directory / "repodata"
    data.mkdir(parents=True)
    index = cr.Repomd()
    for kind, writer in (("primary", cr.PrimaryXmlFile), ("filelists", cr.FilelistsXmlFile)):
        path = data / f"{kind}.xml.gz"
        output = writer(str(path))
        output.set_num_of_pkgs(len(packages))
        for package in packages:
            output.add_pkg(package)
        output.close()
        record = cr.RepomdRecord(kind, str(path))
        record.fill(cr.SHA256)
        index.set_record(record)
    (data / "repomd.xml").write_text(index.xml_dump(), encoding="utf-8")


def describe(paths: Iterable[Path]) -> list[Any]:
    """Read the metadata of local packages, so that they can go into a repository where they are."""
    return [cr.package_from_rpm(str(path), cr.SHA256, path.name, path.parent.as_uri(), 0) for path in paths]


def _urls(packages: Iterable[Any], directory: Path) -> dict[Path, str]:
    """Tell where packages can be downloaded and where to store them."""
    return {
        directory / Path(package.location_href).name: f"{package.location_base}/{quote(package.location_href)}"
        for package in packages
    }


def download_packages(packages: list[Any], directory: Path) -> list[Path]:
    """Download packages and check that they are what the metadata promises."""
    urls = _urls(packages, directory)
    checksums = {path: package.pkgId for path, package in zip(urls, packages, strict=True)}
    download(((url, path, 0) for path, url in urls.items()), lambda path: sha256(path) == checksums[path])
    return list(urls)


def file_entries(packages: list[Any], directory: Path) -> dict[str, dict[str, rpm.file]]:
    """Read the file lists of packages. This only downloads their headers."""
    urls = _urls(packages, directory)
    sizes = (package.rpm_header_end for package in packages)
    download(((url, path, size) for (path, url), size in zip(urls.items(), sizes, strict=True)), lambda _: True)
    return {package.name: rpms.file_entries(path) for path, package in zip(urls, packages, strict=True)}
