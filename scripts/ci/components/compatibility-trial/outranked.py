# Temporary. Makes builds that are lower than the package in cloud-native, from the published one in Base.
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, "/scripts")
import repositories

NAME, OUT = "containernetworking-plugins", Path("/replay")
RELEASES = {"before": "7.azl4", "after": "8.azl4"}


def run(*command, **options):
    return subprocess.run(command, check=True, encoding="utf-8", stdout=subprocess.PIPE, **options).stdout


repository = repositories.load("base", "base/x86_64", OUT / "cache", None, files=False)
[package] = [p for p in repository.packages if (p.name, p.version, p.release) == (NAME, "1.9.1", "6.azl4")]
[path] = repositories.download_packages([package], OUT / "old")
tree = OUT / "tree"
tree.mkdir()
subprocess.run(f"rpm2archive --nocompression - < {path} | tar -x -C {tree}", shell=True, check=True)
files = [
    f"%dir {name}" if (tree / name.lstrip("/")).is_dir() and not (tree / name.lstrip("/")).is_symlink() else name
    for name in run("rpm", "-qpl", str(path)).splitlines()
]
provides = [line for line in run("rpm", "-qp", "--provides", str(path)).splitlines() if not line.startswith(NAME)]
print("scriptlets:", run("rpm", "-qp", "--scripts", str(path)))
for side in sys.argv[1:]:
    release = RELEASES[side]
    spec = OUT / f"{side}.spec"
    head = ["%global debug_package %{nil}", "%global __os_install_post %{nil}", "%global _build_id_links none"]
    head += [f"Name: {NAME}", "Version: 1.9.1", f"Release: {release}", "Summary: A trial", "License: Apache-2.0"]
    head += [f"Provides: {line.replace('6.azl4', release)}" for line in provides if "(64bit)" not in line]
    text = [*head, "%description", "A trial.", "%install", "mkdir -p %{buildroot}", f"cp -a {tree}/. %{{buildroot}}/"]
    spec.write_text("\n".join([*text, "%files", *files]) + "\n", encoding="utf-8")
    target = OUT / "builds" / f"build-{side}-x86_64"
    (target / "rpms" / "rpm-base").mkdir(parents=True)
    run("rpmbuild", "-bb", "--define", f"_rpmdir {OUT}/built", "--define", f"_topdir {OUT}/top-{side}", str(spec))
    [made] = (OUT / "built").glob(f"x86_64/*-{release}.x86_64.rpm")
    made.rename(target / "rpms" / "rpm-base" / made.name)
    (target / "status.json").write_text(json.dumps({NAME: {"status": "built"}}))
    print(side, run("rpm", "-qp", "--queryformat", "%{nevra} from %{sourcerpm}", str(target / "rpms/rpm-base" / made.name)))
plan = {"components": {NAME: "changed"}, "as_of": int(datetime(2026, 12, 5, tzinfo=UTC).timestamp())}
plan |= {"repository": "microsoft/azurelinux", "number": 0, "title": "A trial", "state": "merged", "head": "0" * 40}
(OUT / "plan.json").write_text(json.dumps(plan | {"before": "0" * 40, "after": "0" * 40}))