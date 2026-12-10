#!/usr/bin/python
# -- coding: utf-8 --
"""Check the version increase of the working tree against a base commit, see CONTRIBUTING.md#versioning.

- A change of a public API path needs a higher version in `slurm_workflows/__init__.py`.
- A new version is the next PATCH, MINOR or MAJOR version of the base.
- The first section of `CHANGELOG.md` names the new version. Its headings set the minimum increase.

The tool uses only the standard library, so it runs with the Python 3.6 of the login node.
"""
import argparse
import enum
import os
import re
import subprocess
import sys
from typing import Optional

VERSION_FILE = "slurm_workflows/__init__.py"
CHANGELOG_FILE = "CHANGELOG.md"
GUIDE = "CONTRIBUTING.md#versioning"

# A change of these paths changes the public API.
API_DIRS = ("slurm_workflows/", "scripts/", "templates/", "pipelines/", "project_settings/")
API_FILES = ("setup.py",)


class Level(enum.IntEnum):
    """The level of a version increase. A higher level is a larger increase."""

    PATCH = 0
    MINOR = 1
    MAJOR = 2


# The minimum increase of each changelog heading from version 1.0.0. Before 1.0.0, MAJOR becomes MINOR.
HEADING_LEVELS = {"Breaking": Level.MAJOR, "Added": Level.MINOR, "Changed": Level.MINOR, "Fixed": Level.PATCH}

# The regular expression of semver.org with numbered groups, see doc/semver.md.
SEMVER_PATTERN = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$")
VERSION_LINE = re.compile(r'^__version__ = "([^"]*)"$', re.MULTILINE)
SECTION_LINE = re.compile(r"^## (\S+) - \d{4}-\d{2}-\d{2}$")


def parse_version(
    text: str,
) -> tuple:
    """Parse a normal version `X.Y.Z`.

    Args:
        text: The version.

    Returns:
        tuple: Major, minor and patch version as integers.

    Raises:
        ValueError: The text is not a semantic version, or it has a pre-release or build part.
    """
    match = SEMVER_PATTERN.match(text)
    if match is None:
        raise ValueError(f"'{text}' is not a semantic version.")
    if match.group(4) is not None or match.group(5) is not None:
        raise ValueError(f"'{text}' has a pre-release or build part. Use a normal version X.Y.Z.")
    return tuple(int(part) for part in match.group(1, 2, 3))


def format_version(
    version: tuple,
) -> str:
    """Return the text `X.Y.Z` of a version tuple."""
    return ".".join(str(part) for part in version)


def read_version(
    source: str,
) -> Optional[str]:
    """Return the value of `__version__` in the source of `slurm_workflows/__init__.py`, or None."""
    match = VERSION_LINE.search(source)
    return None if match is None else match.group(1)


def next_versions(
    base: tuple,
) -> dict:
    """Return the next PATCH, MINOR and MAJOR version of a version.

    Args:
        base: The version.

    Returns:
        dict: Dictionary mapping each level to its next version.
    """
    major, minor, patch = base
    return {Level.PATCH: (major, minor, patch + 1), Level.MINOR: (major, minor + 1, 0),
            Level.MAJOR: (major + 1, 0, 0)}


def bump_level(
    base: tuple,
    head: tuple,
) -> Optional[Level]:
    """Return the level of the step from base to head, or None if head is not a next version of base."""
    for level, version in next_versions(base).items():
        if version == head:
            return level
    return None


def required_level(
    headings: list,
    major: int,
) -> Level:
    """Return the minimum increase of the changelog headings.

    Major version zero is for initial development (SemVer item 4). There, a breaking change raises the minor version.

    Args:
        headings: Headings of the changelog section, all keys of HEADING_LEVELS.
        major: Major version of the base.

    Returns:
        Level: The minimum increase.
    """
    level = max(HEADING_LEVELS[heading] for heading in headings)
    return min(level, Level.MINOR) if major == 0 else level


def read_changelog(
    text: str,
) -> tuple:
    """Read the first version section of the changelog.

    Args:
        text: Text of `CHANGELOG.md`.

    Returns:
        tuple: The version of the section, and a dictionary mapping each heading to its entries.

    Raises:
        ValueError: The changelog has no version section, or an entry has no heading.
    """
    version = None
    headings = {}
    heading = None
    for line in text.splitlines():
        if line.startswith("## "):
            if version is not None:
                break
            match = SECTION_LINE.match(line)
            if match is None:
                raise ValueError(f"The first section of {CHANGELOG_FILE} must start with "
                                 f"'## X.Y.Z - YYYY-MM-DD', not '{line}'.")
            version = match.group(1)
        elif version is None:
            continue
        elif line.startswith("### "):
            heading = line[4:].strip()
            headings.setdefault(heading, [])
        elif line.startswith("- "):
            if heading is None:
                raise ValueError(f"The entry '{line}' of {CHANGELOG_FILE} has no heading.")
            headings[heading].append(line[2:])

    if version is None:
        raise ValueError(f"{CHANGELOG_FILE} has no section '## X.Y.Z - YYYY-MM-DD'.")
    return version, headings


def changelog_problems(
    section_version: str,
    headings: dict,
    version: str,
) -> list:
    """Return the problems of the first changelog section.

    Args:
        section_version: Version of the section.
        headings: Dictionary mapping each heading of the section to its entries.
        version: The new version.

    Returns:
        list: One message per problem.
    """
    allowed = ", ".join(HEADING_LEVELS)
    problems = []
    if section_version != version:
        problems.append(f"The first section of {CHANGELOG_FILE} is {section_version}, "
                        f"not the new version {version}.")
    if not headings:
        problems.append(f"The section {section_version} of {CHANGELOG_FILE} has no heading. Use {allowed}.")
    unknown = [heading for heading in headings if heading not in HEADING_LEVELS]
    if unknown:
        problems.append(f"Unknown heading in {CHANGELOG_FILE}: {', '.join(unknown)}. Use {allowed}.")
    empty = [heading for heading, entries in headings.items() if not entries]
    if empty:
        problems.append(f"Heading without an entry '- ...' in {CHANGELOG_FILE}: {', '.join(empty)}.")
    return problems


def check(
    base_version: str,
    head_version: str,
    api_changes: list,
    changelog: str,
) -> list:
    """Return the problems of a change. An empty list means that the check passed.

    Args:
        base_version: `__version__` of the base, or None if the base has none.
        head_version: `__version__` of the working tree, or None if it has none.
        api_changes: The changed files in API_DIRS and API_FILES.
        changelog: Text of `CHANGELOG.md` of the working tree, or None if the file does not exist.

    Returns:
        list: One message per problem.
    """
    if head_version is None:
        return [f"{VERSION_FILE} has no line '__version__ = \"X.Y.Z\"'."]
    try:
        head = parse_version(head_version)
        base = None if base_version is None else parse_version(base_version)
    except ValueError as exc:
        return [str(exc)]

    if head == base:
        if not api_changes:
            return []
        return [f"The version stays {head_version}, but these files change the public API: "
                f"{', '.join(api_changes)}. Raise the version in {VERSION_FILE} and add a section to "
                f"{CHANGELOG_FILE}."]

    level = None
    if base is not None:
        level = bump_level(base, head)
        if level is None:
            options = ", ".join(format_version(version) for version in next_versions(base).values())
            return [f"{head_version} is not a next version of {base_version}. Use one of {options}."]

    if changelog is None:
        return [f"{CHANGELOG_FILE} does not exist."]
    try:
        section_version, headings = read_changelog(changelog)
    except ValueError as exc:
        return [str(exc)]
    problems = changelog_problems(section_version, headings, head_version)
    if problems:
        return problems
    # A base without a version is older than the versioning, so the first version has no minimum increase.
    if base is None:
        return []

    required = required_level(list(headings), base[0])
    if level < required:
        return [f"The headings {', '.join(headings)} of {CHANGELOG_FILE} need a {required.name} increase, but "
                f"{base_version} -> {head_version} is a {level.name} increase. "
                f"Use {format_version(next_versions(base)[required])}."]
    return []


def is_api_path(
    path: str,
) -> bool:
    """Return whether a path relative to the repository root is part of the public API."""
    return path in API_FILES or path.startswith(API_DIRS)


def git(
    args: list,
    cwd: str,
) -> subprocess.CompletedProcess:
    """Run a git command and capture its output."""
    return subprocess.run(["git"] + args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True)


def git_output(
    args: list,
    cwd: str,
) -> str:
    """Return the output of a git command.

    Raises:
        RuntimeError: The git command failed.
    """
    result = git(args, cwd)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def read_text(
    path: str,
) -> Optional[str]:
    """Return the text of a file, or None if it does not exist."""
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as myfile:
        return myfile.read()


def main(
    argv: list = None,
) -> int:
    """Check the version increase of the working tree.

    Args:
        argv: The command line options, or None for `sys.argv[1:]`.

    Returns:
        int: 0 if the check passed, else 1.
    """
    parser = argparse.ArgumentParser(
        description="Check that a change of the public API raises the version of slurm-workflows, and that "
        f"{CHANGELOG_FILE} describes the new version. Compares the working tree with the base. See {GUIDE}.")
    parser.add_argument("-b", "--base", type=str, default="origin/main",
                        help="Commit or branch to compare with. Default: origin/main. Run 'git fetch' first.")
    args = parser.parse_args(argv)

    try:
        root = git_output(["rev-parse", "--show-toplevel"], os.getcwd()).strip()
        if git(["rev-parse", "--verify", "--quiet", f"{args.base}^{{commit}}"], root).returncode != 0:
            print(f"Error: the base {args.base} is not a commit. Run 'git fetch' first.")
            return 1
        merge_base = git_output(["merge-base", args.base, "HEAD"], root).strip()
        # --no-renames lists both paths of a moved file.
        changed = git_output(["diff", "--name-only", "--no-renames", "-z", merge_base], root).split("\0")
        changed += git_output(["ls-files", "--others", "--exclude-standard", "-z"], root).split("\0")
    except RuntimeError as exc:
        print(f"Error: {exc}")
        return 1

    # The new version follows the version of the base, e.g. the newest main, also for a branch behind it.
    # The changed files come from the merge base, so a change on the base since the branch point does not count.
    # The base has no version file before the version was introduced.
    base_source = git(["show", f"{args.base}:{VERSION_FILE}"], root)
    base_version = read_version(base_source.stdout) if base_source.returncode == 0 else None
    head_source = read_text(os.path.join(root, VERSION_FILE))
    head_version = None if head_source is None else read_version(head_source)
    api_changes = sorted(set(path for path in changed if path and is_api_path(path)))

    problems = check(base_version, head_version, api_changes, read_text(os.path.join(root, CHANGELOG_FILE)))
    if problems:
        for problem in problems:
            print(f"Error: {problem}")
        print(f"See {GUIDE}.")
        return 1

    if head_version == base_version:
        print(f"The version stays {head_version}. No file of the public API changed.")
    elif base_version is None:
        print(f"The base has no version. {CHANGELOG_FILE} describes the version {head_version}.")
    else:
        print(f"The version goes from {base_version} to {head_version}, and {CHANGELOG_FILE} describes it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
