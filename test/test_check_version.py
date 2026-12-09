#!/usr/bin/python
# -- coding: utf-8 --
"""Tests of the version check `tools/check_version.py`."""
import os
import sys
import tempfile
import unittest

from stubs import REPOSITORY_DIR, run, write_file

CHECK_VERSION = os.path.join(REPOSITORY_DIR, "tools", "check_version.py")
sys.path.insert(0, os.path.dirname(CHECK_VERSION))

from check_version import Level, bump_level, changelog_problems, check, parse_version  # noqa: E402
from check_version import read_changelog, required_level  # noqa: E402


def changelog(version: str, *headings: str) -> str:
    """Return a changelog whose first section is version, with one entry per heading."""
    lines = ["# Changelog", "", f"## {version} - 2026-12-09", ""]
    for heading in headings:
        lines += [f"### {heading}", "", f"- An entry of {heading}.", ""]
    lines += ["## 0.0.1 - 2026-01-01", "", "### Fixed", "", "- An old entry.", ""]
    return "\n".join(lines)


class VersionTest(unittest.TestCase):

    def test_parse_version(self):
        self.assertEqual(parse_version("0.12.3"), (0, 12, 3))
        for text in ["01.2.3", "1.2", "v1.2.3", "1.2.3-rc.1", "1.2.3+build.5"]:
            with self.assertRaises(ValueError, msg=text):
                parse_version(text)

    def test_bump_level(self):
        self.assertEqual(bump_level((0, 1, 0), (0, 1, 1)), Level.PATCH)
        self.assertEqual(bump_level((0, 1, 4), (0, 2, 0)), Level.MINOR)
        self.assertEqual(bump_level((0, 1, 4), (1, 0, 0)), Level.MAJOR)
        for head in [(0, 3, 0), (0, 2, 1), (0, 1, 0), (0, 0, 9)]:
            self.assertIsNone(bump_level((0, 1, 0), head), head)

    def test_required_level(self):
        self.assertEqual(required_level(["Fixed"], 0), Level.PATCH)
        self.assertEqual(required_level(["Fixed", "Added"], 0), Level.MINOR)
        self.assertEqual(required_level(["Changed"], 1), Level.MINOR)
        self.assertEqual(required_level(["Breaking"], 0), Level.MINOR)
        self.assertEqual(required_level(["Breaking", "Fixed"], 1), Level.MAJOR)


class ChangelogTest(unittest.TestCase):

    def test_first_section_only(self):
        version, headings = read_changelog(changelog("0.2.0", "Added", "Fixed"))

        self.assertEqual(version, "0.2.0")
        self.assertEqual(headings, {"Added": ["An entry of Added."], "Fixed": ["An entry of Fixed."]})

    def test_repeated_heading_keeps_entries(self):
        _, headings = read_changelog(changelog("0.2.0", "Added", "Fixed", "Added"))

        self.assertEqual(headings["Added"], ["An entry of Added.", "An entry of Added."])

    def test_invalid_changelog(self):
        texts = ["# Changelog\n", "## 0.2.0\n\n### Added\n\n- An entry.\n", "## 0.2.0 - 2026-12-09\n\n- An entry.\n"]
        for text in texts:
            with self.assertRaises(ValueError, msg=text):
                read_changelog(text)

    def test_changelog_problems(self):
        self.assertEqual(changelog_problems("0.2.0", {"Added": ["An entry."]}, "0.2.0"), [])
        self.assertIn("not the new version 0.2.0", changelog_problems("0.1.1", {"Added": ["An entry."]}, "0.2.0")[0])
        self.assertIn("no heading", changelog_problems("0.2.0", {}, "0.2.0")[0])
        self.assertIn("Unknown heading", changelog_problems("0.2.0", {"Removed": ["An entry."]}, "0.2.0")[0])
        self.assertIn("without an entry", changelog_problems("0.2.0", {"Added": []}, "0.2.0")[0])

    def test_check_levels(self):
        self.assertEqual(check("0.1.0", "0.1.1", ["templates/a.template"], changelog("0.1.1", "Fixed")), [])
        self.assertEqual(check("0.1.0", "0.2.0", [], changelog("0.2.0", "Fixed")), [])
        self.assertEqual(check("0.1.0", "0.2.0", [], changelog("0.2.0", "Breaking")), [])
        self.assertEqual(check("1.1.0", "2.0.0", [], changelog("2.0.0", "Breaking")), [])
        self.assertIn("Use 0.2.0", check("0.1.0", "0.1.1", [], changelog("0.1.1", "Added"))[0])
        self.assertIn("Use 2.0.0", check("1.1.0", "1.2.0", [], changelog("1.2.0", "Breaking"))[0])
        self.assertIn("does not exist", check("0.1.0", "0.1.1", [], None)[0])
        self.assertIn("no line", check("0.1.0", None, [], None)[0])


class CheckVersionScriptTest(unittest.TestCase):
    """Run the tool in a git repository whose tag 'base' has the version 0.1.0."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        self.git("init", "-q")
        self.set_version("0.1.0", changelog("0.1.0", "Added"))
        write_file(os.path.join(self.repo, "templates", "step.template"), "#!/bin/bash\n")
        write_file(os.path.join(self.repo, "doc", "guide.md"), "# Guide\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("tag", "base")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.org"]
        result = run(["git", "-C", self.repo] + identity + list(args))
        self.assertEqual(result.returncode, 0, result.stderr)

    def set_version(self, version, changelog_text):
        write_file(os.path.join(self.repo, "slurm_workflows", "__init__.py"), f'__version__ = "{version}"\n')
        write_file(os.path.join(self.repo, "CHANGELOG.md"), changelog_text)

    def check_version(self, base="base"):
        return run([sys.executable, CHECK_VERSION, "--base", base], cwd=self.repo)

    def assert_check(self, returncode, text=None):
        result = self.check_version()
        self.assertEqual(result.returncode, returncode, result.stdout + result.stderr)
        if text is not None:
            self.assertIn(text, result.stdout)

    def test_api_change_without_increase(self):
        write_file(os.path.join(self.repo, "templates", "step.template"), "#!/bin/bash\n#SBATCH -t 01:00:00\n")

        self.assert_check(1, "templates/step.template")

    def test_new_untracked_file_without_increase(self):
        write_file(os.path.join(self.repo, "scripts", "new.py"), "")

        self.assert_check(1, "scripts/new.py")

    def test_doc_change_without_increase(self):
        write_file(os.path.join(self.repo, "doc", "guide.md"), "# Guide\n\nMore text.\n")

        self.assert_check(0, "stays 0.1.0")

    def test_fix_with_patch_increase(self):
        write_file(os.path.join(self.repo, "templates", "step.template"), "#!/bin/bash\n#SBATCH -t 01:00:00\n")
        self.set_version("0.1.1", changelog("0.1.1", "Fixed"))

        self.assert_check(0, "from 0.1.0 to 0.1.1")

    def test_feature_with_patch_increase(self):
        self.set_version("0.1.1", changelog("0.1.1", "Added"))

        self.assert_check(1, "need a MINOR increase")

    def test_feature_with_minor_increase(self):
        self.set_version("0.2.0", changelog("0.2.0", "Added"))

        self.assert_check(0)

    def test_skipped_version(self):
        self.set_version("0.3.0", changelog("0.3.0", "Added"))

        self.assert_check(1, "Use one of 0.1.1, 0.2.0, 1.0.0")

    def test_committed_change(self):
        self.set_version("0.2.0", changelog("0.2.0", "Added"))
        self.git("commit", "-q", "-a", "-m", "feature")

        self.assert_check(0, "from 0.1.0 to 0.2.0")

    def test_base_without_version(self):
        self.git("rm", "-q", "slurm_workflows/__init__.py")
        self.git("commit", "-q", "-m", "no version")
        self.git("tag", "-f", "base")
        self.set_version("0.1.0", changelog("0.1.0", "Added"))

        self.assert_check(0, "The base has no version")

    def test_unknown_base(self):
        result = self.check_version("no-such-branch")

        self.assertEqual(result.returncode, 1)
        self.assertIn("not a commit", result.stdout)


if __name__ == "__main__":
    unittest.main()
