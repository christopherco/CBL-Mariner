# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""The compatibility rules: each kind of difference, how serious it is and what it means.

The checks report differences as Change objects and never decide about their level. This
table does, so it is the only place to look at or to change when a rule changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from markup import code
from packages import counted, some_of

if TYPE_CHECKING:
    from collections.abc import Iterable

FAIL = "fail"
REVIEW = "review"
LISTED = "listed"
LEVELS = (FAIL, REVIEW, LISTED)

# In the order of the report.
CHECKS = {
    "libraries": "Shared libraries",
    "headers": "C headers",
    "metadata": "Package metadata",
    "others": "Dependencies of other packages",
    "new": "Dependencies and files of the new packages",
    "transactions": "Install, update, downgrade, remove",
}


@dataclass(frozen=True)
class Kind:
    """One rule. The texts can refer to the package, the subject and the items of a finding."""

    check: str
    level: str
    title: str
    # The title for several items. If the finding needs no attention, this is for several findings instead.
    many: str = ""
    effect: str = ""
    # What happens to programs that nobody here knows.
    customers: str = ""
    # The effect if a change only reaches old versions of symbols. The level and title are others if nobody uses these.
    outdated: str = ""
    outdated_level: str = ""
    outdated_title: str = ""
    # The title if it is known which functions and variables a change reaches.
    reached: str = ""
    # The title if another library took the place of the only lost one.
    replaced: str = ""


KINDS = {
    "library-gone": Kind(
        "libraries",
        FAIL,
        "The public library {item} is gone, and no current package provides it",
        "{count} public libraries of {package} are gone, and no current package provides them",
        "Programs that are linked to such a library do not start without it.",
        "Customers' own programs may use it, and those would no longer start.",
        replaced="{new} replaced the public library {item}, which no current package provides any more",
    ),
    "symbol-gone": Kind(
        "libraries",
        FAIL,
        "The symbol {item} is gone from the public library {subject}",
        "{count} symbols are gone from the public library {subject}",
        "Programs that use such a symbol do not start, or stop when they need it.",
        "Customers' own programs may use what is gone, and those would no longer start, or stop when they need it.",
        "Programs that were built with an older version of the library do not start, or stop when they need it.",
    ),
    "abi-incompatible": Kind(
        "libraries",
        FAIL,
        "The public library {subject} changed in an incompatible way",
        effect="Programs that were built with the published headers exchange wrong data with it until they are "
        "rebuilt.",
        customers="Customers' own programs may use what changed, and those would exchange wrong data with the library "
        "until they are rebuilt.",
        outdated="Programs that were built with an older version of the library may exchange wrong data with it until "
        "they are rebuilt. The change can also repair something for them, so compare it with the headers of that "
        "version.",
        outdated_level=REVIEW,
        outdated_title="The public library {subject} changed, but only for programs that were built with an older "
        "version",
    ),
    "symbol-not-default": Kind(
        "libraries",
        REVIEW,
        "The symbol {item} of the public library {subject} is no longer the default version",
        "{count} symbols of the public library {subject} are no longer the default version",
        "Programs that were built with the published library keep working. But the linker no longer finds such a "
        "symbol, so programs that use it cannot be built any more.",
        "Customers' own programs may use it, and those could no longer be built.",
    ),
    "library-hidden": Kind(
        "libraries",
        FAIL,
        "The public library {item} is no longer where programs look for it",
        "{count} public libraries of {package} are no longer where programs look for them",
        "Programs that are linked to such a library do not start, although all packages can still be installed.",
        "Customers' own programs may use it, and those would no longer start.",
    ),
    "library-elsewhere": Kind(
        "libraries",
        REVIEW,
        "The public library {item} is gone here, but another package still provides it",
        "{count} public libraries of {package} are gone here, but other packages still provide them",
        "Programs that are linked to such a library only keep working if the other package gets installed too.",
        "Customers' own programs may use it, and those would only start if the other package gets installed too.",
    ),
    "abi-changed": Kind(
        "libraries",
        REVIEW,
        "The public library {subject} uses types that changed",
        effect="Programs that were built with the published headers still use the old types until they are rebuilt. "
        "Whether that goes wrong depends on how they use them.",
        customers="Customers' own programs may use what changed. Those can go wrong until they are rebuilt.",
        outdated="Programs that were built with an older version of the library may use other types than it does now, "
        "until they are rebuilt. Whether that goes wrong depends on how they use them.",
        reached="{who} of the public library {subject} {use} a type that changed{names}",
    ),
    "internal-changed": Kind(
        "libraries",
        REVIEW,
        "Internal functions of the public library {subject} changed or disappeared",
        effect="Nothing public in the headers uses them, and no other published Azure Linux package does. Only a "
        "program that uses private names would break.",
    ),
    "abi-internal": Kind(
        "libraries",
        LISTED,
        "Types changed that only {subject} itself uses",
        "Types changed in {count} libraries that only the library itself uses",
    ),
    "private-library": Kind(
        "libraries", LISTED, "The private library {subject} changed", "{count} private libraries changed"
    ),
    "private-symbol-gone": Kind(
        "libraries",
        LISTED,
        "{subject} no longer exports symbols that it marks as private",
        "{count} libraries no longer export symbols that they mark as private",
    ),
    "rust-symbol-gone": Kind(
        "libraries",
        LISTED,
        "{subject} lost Rust functions, which nothing else can link to",
        "{count} libraries lost Rust functions, which nothing else can link to",
    ),
    "symbol-added": Kind(
        "libraries", LISTED, "{subject} exports more symbols", "{count} libraries export more symbols"
    ),
    "library-added": Kind(
        "libraries", LISTED, "{package} contains another library", "{count} packages contain other libraries"
    ),
    "macro-gone": Kind(
        "headers",
        REVIEW,
        "The public macro {item} disappeared from the headers of {package}",
        "{count} public macros disappeared from the headers of {package}",
        "Source code that uses what is gone no longer compiles.",
    ),
    "macro-changed": Kind(
        "headers",
        REVIEW,
        "The public macro {item} changed in the headers of {package}",
        "{count} public macros changed in the headers of {package}",
        "Programs keep the old value until they are rebuilt, but the library already works with the new one.",
    ),
    "inline-gone": Kind(
        "headers",
        REVIEW,
        "The public inline function {item} disappeared from the headers of {package}",
        "{count} public inline functions disappeared from the headers of {package}",
        "Source code that uses what is gone no longer compiles.",
    ),
    "inline-changed": Kind(
        "headers",
        REVIEW,
        "The public inline function {item} changed in the headers of {package}",
        "{count} public inline functions changed in the headers of {package}",
        "Programs contain a copy of the old code until they are rebuilt.",
    ),
    "header-gone": Kind(
        "headers",
        REVIEW,
        "The public header {item} disappeared from {package}",
        "{count} public headers disappeared from {package}",
        "Source code that includes what is gone no longer compiles.",
    ),
    "declaration-gone": Kind(
        "headers",
        REVIEW,
        "The public declaration {item} disappeared from the headers of {package}",
        "{count} public declarations disappeared from the headers of {package}",
        "Source code that uses what is gone no longer compiles.",
    ),
    "declaration-changed": Kind(
        "headers",
        REVIEW,
        "The public declaration {item} changed in the headers of {package}",
        "{count} public declarations changed in the headers of {package}",
        "Source code that uses what changed may no longer compile, or behaves differently after it is rebuilt.",
    ),
    "linkage-lost": Kind(
        "headers",
        REVIEW,
        'The headers of {package} no longer declare the function {item} as `extern "C"`',
        'The headers of {package} no longer declare {count} functions as `extern "C"`',
        "C++ code that calls what changed can no longer be linked, because it looks for functions with C++ names.",
    ),
    "header-added": Kind(
        "headers", LISTED, "The headers of {package} declare more", "The headers of {count} packages declare more"
    ),
    "version-macro": Kind(
        "headers",
        LISTED,
        "Version macros have new values in the headers of {package}",
        "Version macros have new values in the headers of {count} packages",
    ),
    "package-gone": Kind(
        "metadata",
        FAIL,
        "The package {package} disappears from its channel, and no new package obsoletes it",
        effect="Systems that have it get no more updates for it, and it can hold back updates of other packages.",
    ),
    "version-not-higher": Kind(
        "metadata",
        FAIL,
        "The version of {package} is not higher than the published one",
        effect="dnf does not offer the new build as an update.",
    ),
    "update-hidden": Kind(
        "metadata",
        REVIEW,
        "The repository {subject} has a version of {package} that is not lower, so customers do not get the new one",
        effect="dnf takes the highest version, and this repository is switched on by default. What else this report "
        "says about the package is for customers who have switched it off.",
    ),
    "provides-gone": Kind(
        "metadata",
        REVIEW,
        "The virtual Provides {item} of {package} is gone or lost its version",
        "{count} virtual Provides of {package} are gone or lost their version",
        "Packages and scripts that ask for such a name no longer find it.",
    ),
    "file-gone": Kind(
        "metadata",
        REVIEW,
        "The file {item} is gone from {package}",
        "{count} files that others can rely on are gone from {package}",
        "Scripts, services and builds that use what is gone stop working.",
    ),
    "link-broken": Kind(
        "metadata",
        REVIEW,
        "The link {item} of {package} now leads nowhere",
        "{count} links of {package} that others can rely on now lead nowhere",
        "Scripts, services and builds that use such a link stop working.",
    ),
    "file-access": Kind(
        "metadata",
        REVIEW,
        "Owner, mode or capabilities of {item} changed in {package}",
        "Owner, mode or capabilities of {count} files changed in {package}",
        "Users and services can lose access that they had, or get access that they did not have.",
    ),
    "config-flag": Kind(
        "metadata",
        REVIEW,
        "The file {item} in {package} lost its protection as a configuration file",
        "{count} files in {package} lost their protection as configuration files",
        "An update can replace local changes in them.",
    ),
    "scriptlet": Kind(
        "metadata",
        REVIEW,
        "The scriptlet {item} of {package} changed",
        "{count} scriptlets of {package} changed",
        "The package does something else than before when it is installed, updated or removed.",
    ),
    "package-added": Kind("metadata", LISTED, "There is a new package {package}", "There are {count} new packages"),
    "package-shadowed": Kind(
        "metadata",
        LISTED,
        "Nobody gets {package} from this build, because another component has a version that is not lower",
        "Nobody gets {count} packages from this build, because other components have versions that are not lower",
    ),
    "package-renamed": Kind(
        "metadata",
        LISTED,
        "{package} is gone, but a new package obsoletes it",
        "{count} packages are gone, but new packages obsolete them",
    ),
    "feature-gone": Kind(
        "metadata",
        LISTED,
        "The package {package} is gone, which was for an optional feature of a Rust crate",
        "{count} packages are gone, which were for optional features of Rust crates",
    ),
    "package-promoted": Kind(
        "metadata",
        LISTED,
        "{package} moves from Build Dependencies to Base",
        "{count} packages move from Build Dependencies to Base",
    ),
    "file-removed": Kind(
        "metadata", LISTED, "Other files are gone from {package}", "Other files are gone from {count} packages"
    ),
    "file-moved": Kind(
        "metadata",
        LISTED,
        "Files moved from {package} to a package that it brings along",
        "Files moved from {count} packages to others that these bring along",
    ),
    "file-renamed": Kind(
        "metadata",
        LISTED,
        "Files in {package} have the new version in their name",
        "Files in {count} packages have the new version in their name",
    ),
    "file-added": Kind("metadata", LISTED, "{package} contains more files", "{count} packages contain more files"),
    "provides-added": Kind("metadata", LISTED, "{package} provides more names", "{count} packages provide more names"),
    "requires-gone": Kind("metadata", LISTED, "{package} lost dependencies", "{count} packages lost dependencies"),
    "requires-added": Kind("metadata", LISTED, "{package} gained dependencies", "{count} packages gained dependencies"),
    "package-broken": Kind(
        "others",
        FAIL,
        "The published package {item} can no longer be installed",
        "{count} published packages can no longer be installed",
        "Where such a package is already installed, dnf holds back the update of the packages that this PR changes.",
    ),
    "source-broken": Kind(
        "others",
        REVIEW,
        "The build requirements of the published source package {item} can no longer be installed",
        "The build requirements of {count} published source packages can no longer be installed",
        "Such a package cannot be rebuilt, for example for a security fix, until it is adapted.",
    ),
    "package-excluded": Kind(
        "others",
        REVIEW,
        "{package} can no longer be installed together with the published package {item}",
        "{package} can no longer be installed together with {count} published packages",
        "Systems that have both get no more updates of the changed package.",
    ),
    "package-obsoleted": Kind(
        "others",
        REVIEW,
        "{package} obsoletes the published package {item}",
        "{package} obsoletes {count} published packages",
        "When dnf updates a system that has the other package, it removes that package.",
    ),
    "dependency-missing": Kind(
        "new",
        FAIL,
        "The new package {package} cannot be installed",
        effect="Customers can neither install it nor update to it.",
    ),
    "file-conflict": Kind(
        "new",
        FAIL,
        "{package} and {subject} contain different versions of the same files, but declare no conflict",
        effect="dnf refuses to install both. Where the other package is installed, this one cannot be added or "
        "updated.",
    ),
    "install-failed": Kind("transactions", FAIL, "A fresh installation of the new packages fails"),
    "upgrade-failed": Kind("transactions", FAIL, "The update from the published to the new packages fails"),
    "stays-old": Kind(
        "transactions",
        FAIL,
        "The package {item} stays at its old version when dnf updates the system",
        "{count} packages stay at their old version when dnf updates the system",
        "Systems do not get the update, or only a part of it.",
    ),
    "removal-failed": Kind("transactions", FAIL, "The removal of the new packages fails"),
    "downgrade-failed": Kind(
        "transactions",
        REVIEW,
        "The way back from the new to the published packages fails",
        effect="Customers cannot undo the update with dnf.",
    ),
    "update-untested": Kind(
        "transactions",
        REVIEW,
        "Published packages cannot be installed, so their update could not be tried",
    ),
}


# What the report adds if a change only reaches old versions of symbols.
NOT_DEFAULT = (
    "Those that were built with the published package are not affected: they use a newer version of the same function "
    "or variable, or none at all if there is no newer one."
)
OUTDATED_CUSTOMERS = "Customers' own programs only use it if they were built with an older version of the library."
# The findings about whole libraries, and what their details say in front of the name of the library that replaces one.
LIBRARY_KINDS = {"library-gone", "library-hidden", "library-elsewhere"}
REPLACED = "now "
# How many functions and variables a title names. Those of C++ and Rust have names that nobody can read.
MAX_NAMES = 3
MANGLED = ("_Z", "_R")


@dataclass(frozen=True, order=True)
class Change:
    """One difference between the published packages and a build.

    Equal changes are the same difference. That is how a difference that 4.0 already has is
    told apart from one that the PR causes. So each lost symbol, file or requirement is a
    change of its own, and what identifies it must not vary between two builds of the same
    source, such as a line number.
    """

    kind: str
    package: str
    subject: str = ""
    item: str = ""
    # What happened to the item, for people who read the report.
    detail: str = field(default="", compare=False)
    # What has to be the same in the detail too, for example a new mode. The default is all of it. It is
    # less if the detail only mentions something in addition, such as the library that replaces a lost one.
    identity: str | None = None

    def __post_init__(self) -> None:
        """Let the detail identify the change, unless told otherwise."""
        if self.identity is None:
            object.__setattr__(self, "identity", self.detail)


@dataclass
class Finding:
    """All changes of one kind in one package and subject."""

    kind: str
    package: str
    subject: str
    items: list[tuple[str, str]]
    # For a changed library: the exported symbols that the change reaches.
    symbols: list[str] = field(default_factory=list)
    # The published packages of other components that use the lost libraries or these symbols, and which.
    users: dict[str, list[str]] = field(default_factory=dict)
    # Those of them that are not linked to the library, such as modules. None if nobody looked for these.
    unlinked: list[str] | None = None
    # How many packages could be such users, if these were too many to look into.
    unchecked: int = 0
    # Why there can be more users than these, if so.
    unknown: str = ""
    # Whether some of the symbols can be other functions with the same name, which did not change.
    is_ambiguous: bool = False
    # The symbols with their versions, if none of these versions is the default in the published library.
    outdated: list[str] = field(default_factory=list)
    # The broken packages, each with whether it works again with everything that is published today, if that is known.
    today: dict[str, bool] = field(default_factory=dict)
    # Those of the symbols that are variables, and those that the items are about. libabigail shows a changed type only
    # at the first function that uses it.
    variables: list[str] = field(default_factory=list)
    described: list[str] = field(default_factory=list)

    @property
    def rule(self) -> Kind:
        """The rule that the changes fall under."""
        return KINDS[self.kind]

    @property
    def is_unused(self) -> bool:
        """Whether the changes only reach old versions of symbols that no published package uses.

        A package that does was built with an older version of the library, so the PR breaks it.
        """
        return bool(self.outdated) and not self.users

    @property
    def level(self) -> str:
        """How serious the changes are."""
        return self.rule.outdated_level if self.is_unused and self.rule.outdated_level else self.rule.level

    @property
    def effect(self) -> str:
        """What the changes do to programs and systems."""
        return f"{self.rule.outdated} {NOT_DEFAULT}" if self.outdated else self.rule.effect

    @property
    def customers(self) -> str:
        """What they do to programs that nobody here knows."""
        return OUTDATED_CUSTOMERS if self.outdated else self.rule.customers

    @property
    def title(self) -> str:
        """What changed, as Markdown, in one sentence without a period."""
        names = {item for item, _ in self.items}
        # Several libraries can take the place of one. Then only the details name them.
        details = [detail for _, detail in self.items if detail.startswith(REPLACED) and "," not in detail]
        new = details[0].removeprefix(REPLACED) if len(self.items) == len(details) == 1 else ""
        texts = {"package": self.package, "subject": self.subject, "item": min(names, default=""), "new": new}
        title = self.rule.title
        if self.rule.replaced and new:
            title = self.rule.replaced
        elif self.rule.reached and self.symbols and not self.unknown and not self.is_ambiguous:
            title = self.rule.reached
        elif self.rule.outdated_title and self.is_unused:
            title = self.rule.outdated_title
        elif self.rule.many and self.rule.level != LISTED and len(names) > 1:
            title = self.rule.many
        marked = {name: code(text) for name, text in texts.items()}
        return title.format(**marked, **self._reach(), count=len(names))

    def _reach(self) -> dict[str, str]:
        """Say how many functions and variables a change reaches, and name some if a person can read that."""
        variables = len({*self.variables} & {*self.symbols})
        numbers = ((len(self.symbols) - variables, "function"), (variables, "variable"))
        names = some_of(list(map(code, self.symbols)), MAX_NAMES)
        return {
            "who": " and ".join(counted(number, noun) for number, noun in numbers if number),
            "use": "uses" if len(self.symbols) == 1 else "use",
            "names": "" if any(symbol.startswith(MANGLED) for symbol in self.symbols) else f": {names}",
        }


def group(changes: Iterable[Change]) -> list[Finding]:
    """Combine changes into findings, in the order of the rules."""
    findings: dict[tuple[str, str, str], Finding] = {}
    order = list(KINDS)
    for change in sorted(changes, key=lambda c: (order.index(c.kind), c)):
        key = (change.kind, change.package, change.subject)
        finding = findings.setdefault(key, Finding(*key, items=[]))
        # Two variants of a macro, for example, can change in the same way.
        if change.item and (change.item, change.detail) not in finding.items:
            finding.items.append((change.item, change.detail))
    return list(findings.values())
