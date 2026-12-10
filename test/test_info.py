#!/usr/bin/python
# -- coding: utf-8 --
"""Tests of the setup checks of `slurm_wf.info`: `slurm_workflows/info.py`."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from slurm_workflows import __version__, info
from slurm_workflows.settings import blueprint_settings_file, checks_file, settings_to_placeholders
from slurm_workflows.templates import placeholders_in
from stubs import REPOSITORY_DIR, TEMPLATE_DIR, stub_env, write_executable, write_file

INFO_SCRIPT = os.path.join(REPOSITORY_DIR, "scripts", "info.py")

# Drops 'run -n <env>' and runs the rest with the Python of the tests. Only the environment 'test-env' exists.
MICROMAMBA_STUB = """#!/bin/bash
if [ "$3" != test-env ] ; then
    echo "critical libmamba The given prefix does not exist" >&2
    exit 1
fi
shift 4
exec "{python}" "$@"
"""

# Read by a non-interactive bash. Only the module 'rclone' is available.
MODULE_FUNCTION = 'module() { [ "$1" = is-avail ] && [ "$2" = rclone ]; }\n'


def statuses(results: list) -> dict:
    return {result.name: result.status for result in results}


class TemplateRequirementsTest(unittest.TestCase):
    """The templates give the environments and the modules of a project."""

    def test_cochlea_net(self):
        environments, modules = info.template_requirements(TEMPLATE_DIR)
        self.assertEqual(set(environments), {"<cochlea-net_environment>", "<mobie_environment>"})
        self.assertIn("apply_SGN", environments["<cochlea-net_environment>"])
        self.assertEqual(set(modules), {"rclone"})
        self.assertIn("download_image", modules["rclone"])

    def test_shell_variable_and_option_are_no_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_file(os.path.join(tmp, "step.template"), "module load -q rclone $EXTRA java  # comment\n")
            _, modules = info.template_requirements(tmp)
        self.assertEqual(set(modules), {"rclone", "java"})


class ProjectChecksTest(unittest.TestCase):
    """The checks of a project merge the templates, the settings and the checks file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.template_dir = os.path.join(self.tmp.name, "templates")
        os.makedirs(self.template_dir)
        write_file(os.path.join(self.template_dir, "train.template"),
                   "micromamba activate <environment>\nmodule load rclone\n")
        write_file(os.path.join(self.template_dir, "export.template"), "micromamba activate <export_environment>\n")
        self.settings_file = os.path.join(self.tmp.name, "settings.json")
        self.checks_path = os.path.join(self.tmp.name, "checks.json")

    def tearDown(self):
        self.tmp.cleanup()

    def checks(self, settings: dict, checks: dict = None):
        write_file(self.settings_file, json.dumps(dict(settings, academic_id="", hpc_user="")))
        if checks is not None:
            write_file(self.checks_path, json.dumps(checks))
        environment_calls = []

        def check_environment(name, commands, imports, steps):
            environment_calls.append((name, commands, imports, steps))
            return info.CheckResult(info.OK, f"environment {name}", "")

        with mock.patch.object(info, "check_environment", check_environment), \
                mock.patch.object(info, "check_module", lambda name, steps: info.CheckResult(info.OK, name, "")):
            results = info.project_checks("test-project", self.settings_file, network=False,
                                          template_dir=self.template_dir, checks_path=self.checks_path)
        return results, environment_calls

    def test_two_settings_of_one_environment(self):
        checks = {"environments": {"<export_environment>": {"commands": ["export.run"]},
                                   "extra-env": {"imports": ["numpy"]}}}
        _, calls = self.checks({"environment": "shared", "export_environment": "shared"}, checks)
        self.assertEqual(calls, [("shared", ["export.run"], [], {"train", "export"}),
                                 ("extra-env", [], ["numpy"], set())])

    def test_missing_setting(self):
        results, calls = self.checks({"environment": "train-env"},
                                     {"servers": {"Data server": "<data_server>"}})
        self.assertEqual([call[0] for call in calls], ["train-env"])
        self.assertEqual(statuses(results)["environment <export_environment>"], info.ERROR)
        self.assertEqual(statuses(results)["server Data server"], info.ERROR)

    def test_missing_settings_file(self):
        results = info.project_checks("test-project", self.settings_file, network=False,
                                      template_dir=self.template_dir, checks_path=self.checks_path)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, info.ERROR)
        self.assertIn("not found", results[0].detail)

    def test_invalid_checks_file(self):
        results, _ = self.checks({"environment": "a", "export_environment": "b"}, {"server": {}})
        self.assertEqual(statuses(results)["checks file"], info.ERROR)

    def test_repository(self):
        results, _ = self.checks({"environment": "a", "export_environment": "b",
                                  "repositories": {"missing-tool": os.path.join(self.tmp.name, "missing")}})
        self.assertEqual(statuses(results)["repository missing-tool"], info.ERROR)
        self.assertNotIn("repository slurm-workflows", statuses(results))


class CochleaNetChecksTest(unittest.TestCase):
    """The checks file of cochlea-net is valid, and each of its placeholders is a key of the blueprint."""

    def test_placeholders_are_blueprint_keys(self):
        checks = info.load_checks(checks_file("cochlea-net"))
        self.assertTrue(checks)
        with open(blueprint_settings_file("cochlea-net"), "r") as myfile:
            placeholder_values = settings_to_placeholders(json.load(myfile))
        values = (list(checks["environments"]) + checks["rclone_remotes"] + list(checks["servers"].values()))
        for value in values:
            for name in placeholders_in(value):
                self.assertIn(name, placeholder_values)

    def test_optional_settings_are_blueprint_keys(self):
        checks = info.load_checks(checks_file("cochlea-net"))
        with open(blueprint_settings_file("cochlea-net"), "r") as myfile:
            blueprint = json.load(myfile)
        missing, _ = info.key_differences({}, blueprint)
        nested_keys = set(missing) | {f"{key}.{name}" for key, value in blueprint.items() if isinstance(value, dict)
                                      for name in value}
        self.assertTrue(checks["optional_settings"])
        for key in checks["optional_settings"]:
            self.assertIn(key, nested_keys)

    def test_missing_model_gives_note(self):
        checks = info.load_checks(checks_file("cochlea-net"))
        optional_keys = info.OPTIONAL_SETTINGS + tuple(checks["optional_settings"])
        blueprint_file = blueprint_settings_file("cochlea-net")
        with open(blueprint_file, "r") as myfile:
            settings = json.load(myfile)

        # The deploy step needs the key 'models', so a settings file without it gives a warning.
        without_models = {key: value for key, value in settings.items() if key != "models"}
        results = info.check_settings_keys(without_models, blueprint_file, optional_keys)
        self.assertEqual([result.status for result in results], [info.WARNING])
        self.assertIn("models", results[0].detail)

        del settings["models"]["IHC"]["IHC_v4b"]
        results = info.check_settings_keys(settings, blueprint_file, optional_keys)
        self.assertEqual([result.status for result in results], [info.OK, info.NOTE])
        self.assertIn("models.IHC.IHC_v4b", results[1].detail)


class LoadChecksTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "checks.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file(self):
        self.assertEqual(info.load_checks(self.path), {})

    def test_unknown_key(self):
        write_file(self.path, json.dumps({"server": {}}))
        with self.assertRaisesRegex(ValueError, "unknown keys"):
            info.load_checks(self.path)

    def test_wrong_type(self):
        write_file(self.path, json.dumps({"modules": "rclone"}))
        with self.assertRaisesRegex(ValueError, "must be a JSON list"):
            info.load_checks(self.path)

    def test_optional_settings_must_be_a_list(self):
        write_file(self.path, json.dumps({"optional_settings": "mobie_project"}))
        with self.assertRaisesRegex(ValueError, "must be a JSON list"):
            info.load_checks(self.path)

    def test_unknown_environment_key(self):
        write_file(self.path, json.dumps({"environments": {"env": {"command": ["x"]}}}))
        with self.assertRaisesRegex(ValueError, "environment env"):
            info.load_checks(self.path)


class SettingsTest(unittest.TestCase):
    """The settings are compared with the blueprint, and each path of the settings must exist."""

    def test_key_differences(self):
        blueprint = {"data_dir": "", "models": {"IHC": {"IHC_v11": "", "IHC_v11b": ""}}, "repositories": {}}
        settings = {"data_dir": "", "models": {"IHC": {"IHC_v11": "", "IHC_v12": ""}}, "own_key": 1}
        missing, extra = info.key_differences(settings, blueprint)
        self.assertEqual(missing, ["models.IHC.IHC_v11b", "repositories"])
        self.assertEqual(extra, ["own_key", "models.IHC.IHC_v12"])

    def test_optional_keys(self):
        blueprint = {"data_dir": "", "archive_dir": "", "untracked_files_dirty": False, "mobie_project": "",
                     "repositories": {"tool": "", "extra-tool": ""}}
        with tempfile.TemporaryDirectory() as tmp:
            blueprint_file = os.path.join(tmp, "blueprint.json")
            write_file(blueprint_file, json.dumps(blueprint))
            optional_keys = info.OPTIONAL_SETTINGS + ("mobie_project", "repositories.extra-tool")
            only_optional = info.check_settings_keys({"data_dir": "", "repositories": {"tool": ""}}, blueprint_file,
                                                     optional_keys)
            required = info.check_settings_keys({"repositories": {}}, blueprint_file, optional_keys)
        self.assertEqual([result.status for result in only_optional], [info.OK, info.NOTE])
        self.assertIn("archive_dir, untracked_files_dirty, mobie_project, repositories.extra-tool",
                      only_optional[1].detail)
        self.assertEqual([result.status for result in required], [info.WARNING, info.NOTE])
        self.assertIn("data_dir, repositories.tool", required[0].detail)
        self.assertNotIn("archive_dir", required[0].detail)

    def test_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = {"data_dir": tmp, "archive_dir": os.path.join(tmp, "missing"), "s3_remote": "remote:bucket",
                        "models": {"IHC": {"IHC_v11": tmp}}, "repositories": {"tool": "/missing/tool"}}
            results = info.check_setting_paths(settings)
        self.assertEqual(statuses(results), {"paths": info.OK, "path archive_dir": info.ERROR})
        self.assertIn("2 paths", results[0].detail)


class ServerTest(unittest.TestCase):

    def test_server_address(self):
        self.assertEqual(info.server_address("https://s3.fs.gwdg.de"), ("s3.fs.gwdg.de", 443))
        self.assertEqual(info.server_address("http://host:8080/path"), ("host", 8080))
        self.assertEqual(info.server_address("wfs-medizin.top.gwdg.de:445"), ("wfs-medizin.top.gwdg.de", 445))
        for address in ("host", "host:port", "ftp://host"):
            with self.assertRaises(ValueError):
                info.server_address(address)

    def test_reachable_and_closed(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            self.assertEqual(info.check_server("local", f"127.0.0.1:{port}", True).status, info.OK)
        self.assertEqual(info.check_server("local", f"127.0.0.1:{port}", True).status, info.ERROR)

    def test_no_network(self):
        self.assertEqual(info.check_server("unreachable", "192.0.2.1:445", False).status, info.NOTE)


class EnvironmentTest(unittest.TestCase):
    """One call of the Python of an environment finds the missing commands and imports."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        micromamba = os.path.join(self.tmp.name, "micromamba")
        write_executable(micromamba, MICROMAMBA_STUB.format(python=sys.executable))
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bin_dir)
        write_executable(os.path.join(bin_dir, "tool.present"), "#!/bin/bash\n")
        self.env = {"MAMBA_EXE": micromamba, "PATH": os.pathsep.join([bin_dir, os.environ.get("PATH", "")])}

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, name, commands, imports):
        with mock.patch.dict(os.environ, self.env):
            return info.check_environment(name, commands, imports, {"train"})

    def test_complete(self):
        result = self.check("test-env", ["tool.present"], ["json"])
        self.assertEqual(result.status, info.OK)
        self.assertIn(f"Python {sys.version.split()[0]}", result.detail)

    def test_missing_command_and_import(self):
        result = self.check("test-env", ["tool.present", "tool.missing"], ["json", "no_such_module.sub"])
        self.assertEqual(result.status, info.ERROR)
        self.assertIn("Missing: command tool.missing, import no_such_module.sub", result.detail)

    def test_missing_environment(self):
        result = self.check("other-env", [], [])
        self.assertEqual(result.status, info.ERROR)
        self.assertIn("does not exist", result.detail)


@unittest.skipIf(shutil.which("bash") is None, "bash is missing")
class ModuleTest(unittest.TestCase):

    def test_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            bash_env = write_file(os.path.join(tmp, "bash_env"), MODULE_FUNCTION)
            with mock.patch.dict(os.environ, {"BASH_ENV": bash_env}):
                self.assertEqual(info.check_module("rclone", {"download_image"}).status, info.OK)
                self.assertEqual(info.check_module("java", set()).status, info.ERROR)

    def test_no_module_command(self):
        result = subprocess.CompletedProcess([], 127, "", "module: command not found")
        with mock.patch.object(info, "run_in_shell", return_value=result):
            check = info.check_module("rclone", set())
        self.assertEqual(check.status, info.ERROR)
        self.assertIn("'module' is not available", check.detail)


class RcloneTest(unittest.TestCase):

    def test_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = write_file(os.path.join(tmp, "rclone.conf"), "[cochlea-lightsheet]\ntype = s3\n")
            with mock.patch.dict(os.environ, {"RCLONE_CONFIG": config}):
                self.assertEqual(info.check_rclone_remote("cochlea-lightsheet:bucket", False).status, info.OK)
                self.assertEqual(info.check_rclone_remote("other:bucket", False).status, info.ERROR)


class CommandTest(unittest.TestCase):
    """`scripts/info.py` prints the version first and a block for the project."""

    def test_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_file = os.path.join(tmp, "cochlea-net.json")
            shutil.copy(blueprint_settings_file("cochlea-net"), settings_file)
            result = subprocess.run([sys.executable, INFO_SCRIPT, "-p", "cochlea-net", "-s", settings_file,
                                     "--no-network"], env=stub_env(tmp), stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, universal_newlines=True)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], f"slurm-workflows {__version__}")
        self.assertIn("Project cochlea-net", lines)
        self.assertIn("settings file", result.stdout)
        # The blueprint paths do not exist.
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r"\d+ errors?, \d+ warnings?\.")

    def test_settings_needs_project(self):
        result = subprocess.run([sys.executable, INFO_SCRIPT, "-s", "settings.json"], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("-s needs -p", result.stderr)


if __name__ == "__main__":
    unittest.main()
