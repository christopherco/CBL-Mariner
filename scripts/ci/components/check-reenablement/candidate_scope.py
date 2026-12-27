# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Keep a check re-enablement change real and limited to its own component."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

DISABLED_LIST = "base/comps/component-check-disablement.toml"
COMPONENT_LIST = "base/comps/components.toml"
GROUP = "check-skip-initial-failures"
# azldev disables %check with an "exit 0" below a comment that starts like this.
DISABLED_COMMENT = "# Check section disabled"
DELETED_FILE_MODE = "000000"
REGULAR_FILE_MODES = {DELETED_FILE_MODE, "100644", "100755"}
# "exit 0" or a bare "exit", also in front of an operator or a redirection.
SUCCESSFUL_EXIT = re.compile(r"\s*exit(\s+0+\b|\s*(\d*[<>]|[;&|#)}]|$))")
VERSION = re.compile(r"^(?:Epoch|Version)\s*:.*", re.IGNORECASE | re.MULTILINE)
SECTION = re.compile(
    r"%(package|description|prep|generate_buildrequires|conf|build|install|check|clean|files|changelog"
    r"|(?:pre|post)(?:un|trans)?|(?:trans)?(?:file)?trigger\w*)\b"
)


def group_members(text: str) -> list[str]:
    """Read the disabled components from the list's TOML."""
    return tomllib.loads(text)["component-groups"][GROUP]["components"]


def disabled_components(checkout: Path) -> list[str]:
    """Read the disabled components from a checkout."""
    return group_members((checkout / DISABLED_LIST).read_text(encoding="utf-8"))


def enable_check(text: str, component: str) -> str:
    """Delete only one component's line from the disabled list."""
    line = f'    "{component}",\n'
    updated = text.replace(line, "", 1)
    if group_members(updated) != [name for name in group_members(text) if name != component] or updated == text:
        raise ValueError(f"{component} is not on its own line in {DISABLED_LIST}")
    return updated


def check_exits(spec: str) -> list[str]:
    """List the line above each successful exit in %check, which tells the exits apart."""
    found: list[str] = []
    section = above = ""
    for line in spec.splitlines():
        if match := SECTION.match(line):
            section = match[1]
        elif section == "check" and SUCCESSFUL_EXIT.match(line):
            found.append(above)
        above = line
    return found


def adds_check_exit(before: str, after: str) -> bool:
    """Detect a successful exit in %check that is azldev's or was not in the spec before."""
    known = Counter(line for line in check_exits(before) if not line.startswith(DISABLED_COMMENT))
    return bool(Counter(check_exits(after)) - known)


def _git(*args: str) -> str:
    """Read committed data without running hooks or diff drivers."""
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def _source_pin(lock: str) -> dict[str, object]:
    """Parse a lock without the fingerprint, which changes with every edit of the component."""
    return {key: value for key, value in tomllib.loads(lock).items() if key != "input-fingerprint"}


def _other_components(text: str, component: str) -> dict[str, object]:
    """Parse the shared component list without one component's entry."""
    config = tomllib.loads(text)
    config["components"].pop(component, None)
    return config


def _file_errors(component: str, base: str, head: str) -> list[str]:
    """Describe changed files that go beyond a fix to the component."""
    errors: list[str] = []
    spec_dir = f"specs/{component[0].lower()}/{component}/"
    owned = (f"base/comps/{component}/", f"locks/{component}.lock", spec_dir)
    fields = _git("diff-tree", "-r", "-z", "--no-renames", base, head).split("\0")
    for change, path in zip(fields[::2], fields[1::2], strict=False):
        mode = change.split()[1]
        if mode not in REGULAR_FILE_MODES:
            errors.append(f"{path} is not a regular file")
        elif path not in {DISABLED_LIST, COMPONENT_LIST} and not path.startswith(owned):
            errors.append(f"{path} does not belong to {component}")
        elif path == f"{spec_dir}sources":
            # An overlay can move the package to another version without touching the lock.
            errors.append(f"{path} changes the source archives")
        elif mode == DELETED_FILE_MODE:
            continue
        elif path == f"{spec_dir}{component}.azl.macros":
            # azldev renders build.without = ["tests"] to this file.
            if re.search(r"^%_without_\w*(test|check)", _git("show", f"{head}:{path}"), re.MULTILINE):
                errors.append(f"{path} turns tests off")
        elif path.endswith(".comp.toml"):
            # azldev includes every *.comp.toml, so this one could redefine any component.
            config = tomllib.loads(_git("show", f"{head}:{path}"))
            if list(config) != ["components"] or list(config["components"]) != [component]:
                errors.append(f"{path} must define only {component}")
    return errors


def scope_errors(component: str, base: str, head: str) -> list[str]:
    """Describe everything in base..head that is not a real change to the component."""

    def versions(path: str) -> tuple[str, str]:
        return _git("show", f"{base}:{path}"), _git("show", f"{head}:{path}")

    errors = _file_errors(component, base, head)
    before, after = versions(DISABLED_LIST)
    if after != enable_check(before, component):
        errors.append(f"{DISABLED_LIST} must change only by removing {component}")
    before, after = versions(COMPONENT_LIST)
    if _other_components(before, component) != _other_components(after, component):
        errors.append(f"{COMPONENT_LIST} changes entries other than {component}")
    before, after = versions(f"locks/{component}.lock")
    if _source_pin(before) != _source_pin(after):
        errors.append(f"locks/{component}.lock pins a different source")
    before, after = versions(f"specs/{component[0].lower()}/{component}/{component}.spec")
    if VERSION.findall(before) != VERSION.findall(after):
        errors.append(f"{component}.spec has another version")
    if adds_check_exit(before, after):
        errors.append(f"%check in {component}.spec exits before running the tests")
    return errors


def main() -> int:
    """Edit the disabled list, or check the scope of a finished commit."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("enable").add_argument("component")
    verify = commands.add_parser("verify")
    verify.add_argument("component")
    verify.add_argument("base")
    verify.add_argument("head")
    args = parser.parse_args()

    if args.command == "enable":
        path = Path(DISABLED_LIST)
        path.write_text(enable_check(path.read_text(encoding="utf-8"), args.component), encoding="utf-8")
        return 0
    errors = scope_errors(args.component, args.base, args.head)
    for error in errors:
        print(f"Rejected: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
