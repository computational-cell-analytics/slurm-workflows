#!/usr/bin/python
# -- coding: utf-8 --
"""author: Martin Schilling (martin.schilling@med.uni-goettingen.de), 2026

Logic of `slurm_wf.info`: the version and the state of the clone, and the setup checks of each project.

The checks of a project come from three sources:

- the templates: the environments of `micromamba activate` and the modules of `module load`;
- the settings file: the keys of the blueprint, the paths and the repositories;
- the optional checks file `project_settings/<project>.checks.json`: what the first two cannot give,
  e.g. the servers and the optional settings. Its values can name a setting with the `<key>` syntax of the
  templates.
"""
import collections
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from urllib.parse import urlsplit

from slurm_workflows import REPOSITORY_DIR, __version__
from slurm_workflows.inputs import rclone_config_file, rclone_config_remotes
from slurm_workflows.repositories import get_repository_status, job_repositories
from slurm_workflows.settings import OPTIONAL_SETTINGS, blueprint_settings_file, checks_file, load_settings
from slurm_workflows.settings import project_settings_file, settings_to_placeholders
from slurm_workflows.submission import ACTIVATE_PATTERN, micromamba_executable
from slurm_workflows.templates import TEMPLATE_ROOT, TEMPLATE_SUFFIX, fill_placeholders, template_names

CheckResult = collections.namedtuple("CheckResult", ["status", "name", "detail"])

OK = "ok"
NOTE = "note"
WARNING = "warning"
ERROR = "error"

# Commands which the generic code calls on the login node, with a hint if the command is missing.
GENERAL_COMMANDS = {
    "sbatch": "",
    "scontrol": "",
    "scancel": "",
    "sacct": "",
    "reportseff": " Run 'module load py-reportseff'.",
    "git": "",
}

# The keys of a checks file, and the keys of one of its environments.
CHECKS_KEYS = ("environments", "modules", "optional_settings", "rclone_remotes", "servers")
ENVIRONMENT_KEYS = ("commands", "imports")

MODULE_PATTERN = re.compile(r"^\s*module\s+load\s+(.+)")

# The module which gives rclone on the cluster, if rclone is not on the PATH.
RCLONE_MODULE = "rclone"

UPSTREAM_REMOTE = "origin"
UPSTREAM_BRANCH = "main"

DEFAULT_PORTS = {"https": 443, "http": 80}

# Timeouts in seconds. A cold start of an environment on the cluster file system can take long.
SERVER_TIMEOUT = 5
SHELL_TIMEOUT = 30
FETCH_TIMEOUT = 30
ENVIRONMENT_TIMEOUT = 60

# Runs in the Python of an environment. It imports nothing of the packages, so it is fast. It must
# also run with Python 3.6, because the tests run it with the Python of the tests.
ENVIRONMENT_SNIPPET = """
import importlib.util, json, shutil, sys

def missing(name):
    try:
        return importlib.util.find_spec(name) is None
    except ImportError:
        return True

names = json.loads(sys.argv[1])
print(json.dumps({"python": sys.version.split()[0],
                  "imports": [name for name in names["imports"] if missing(name)],
                  "commands": [name for name in names["commands"] if shutil.which(name) is None]}))
"""


def last_line(
    text: str,
) -> str:
    lines = text.strip().splitlines()
    return lines[-1] if lines else ""


def plural(
    count: int,
    word: str,
) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def run(
    cmd: list,
    timeout: int,
    cwd: str = None,
    env: dict = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)


def run_in_shell(
    command: str,
    timeout: int = SHELL_TIMEOUT,
) -> subprocess.CompletedProcess:
    """Run a command in bash, where the cluster defines `module`.

    A non-interactive bash defines `module` only if the environment exports it, e.g. through
    `BASH_ENV`. A login shell reads the profile, which defines it as well. So the exit code 127
    (command not found) gives a second try in a login shell.

    Args:
        command: The shell command.
        timeout: Timeout of each try in seconds.

    Returns:
        subprocess.CompletedProcess: The result of the last try.
    """
    for option in ("-c", "-lc"):
        result = run(["bash", option, command], timeout)
        if result.returncode != 127:
            break
    return result


def general_info() -> list:
    """Return the version line and the lines of Python and the host."""
    return [f"slurm-workflows {__version__}",
            f"  python  {sys.version.split()[0]} {sys.executable}",
            f"  host    {socket.gethostname()}"]


def check_command(
    command: str,
    hint: str = "",
) -> CheckResult:
    path = shutil.which(command)
    if path is None:
        return CheckResult(ERROR, f"command {command}", f"not found.{hint}")
    return CheckResult(OK, f"command {command}", path)


def check_micromamba() -> CheckResult:
    executable = micromamba_executable()
    if executable is None:
        return CheckResult(ERROR, "command micromamba", "not found. See doc/hpc_01_getting_started.md.")
    return CheckResult(OK, "command micromamba", executable)


def check_repository(
    name: str,
    path: str,
    untracked_files_dirty: bool = False,
) -> CheckResult:
    """Check a git repository and give its branch, its commit and its status.

    A dirty repository gives a warning, because the deploy step stops for it, see `check_dirty()`.

    Args:
        name: Name of the repository.
        path: Local path of the repository.
        untracked_files_dirty: Whether untracked files make the repository dirty.

    Returns:
        CheckResult: The result of the check.
    """
    label = f"repository {name}"
    if shutil.which("git") is None:
        return CheckResult(ERROR, label, f"{path}: git was not found.")
    try:
        status = get_repository_status(path)
    except ValueError as exc:
        return CheckResult(ERROR, label, str(exc))

    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], SHELL_TIMEOUT, cwd=path).stdout.strip()
    commit = run(["git", "rev-parse", "--short", "HEAD"], SHELL_TIMEOUT, cwd=path).stdout.strip()
    detail = f"{path}: {branch}, {commit}, {status}"
    if status == "dirty" or (status == "untracked" and untracked_files_dirty):
        return CheckResult(WARNING, label, f"{detail}. The deploy step stops, unless --allow-dirty is given.")
    return CheckResult(OK, label, detail)


def check_upstream(
    network: bool,
) -> CheckResult:
    """Count the commits of origin/main which the clone does not have.

    Args:
        network: Fetch origin/main first. Without it, the count uses the last fetch.

    Returns:
        CheckResult: The result of the check.
    """
    upstream = f"{UPSTREAM_REMOTE}/{UPSTREAM_BRANCH}"
    if shutil.which("git") is None:
        return CheckResult(NOTE, upstream, "git was not found.")
    if run(["git", "remote", "get-url", UPSTREAM_REMOTE], SHELL_TIMEOUT, cwd=REPOSITORY_DIR).returncode != 0:
        return CheckResult(NOTE, upstream, f"the clone has no remote '{UPSTREAM_REMOTE}'.")

    when = "since the last fetch (--no-network)"
    if network:
        # A prompt for a password or a passphrase would wait forever, so git must fail instead.
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND="ssh -o BatchMode=yes")
        try:
            result = run(["git", "fetch", "--quiet", UPSTREAM_REMOTE, UPSTREAM_BRANCH], FETCH_TIMEOUT,
                         cwd=REPOSITORY_DIR, env=env)
        except subprocess.TimeoutExpired:
            return CheckResult(WARNING, upstream, f"git fetch gave no answer after {FETCH_TIMEOUT} s.")
        if result.returncode != 0:
            return CheckResult(WARNING, upstream, f"git fetch failed: {last_line(result.stderr)}")
        when = "fetched now"

    result = run(["git", "rev-list", "--count", f"HEAD..{upstream}"], SHELL_TIMEOUT, cwd=REPOSITORY_DIR)
    if result.returncode != 0:
        return CheckResult(NOTE, upstream, f"not found: {last_line(result.stderr)}")
    behind = int(result.stdout.strip())
    if behind == 0:
        return CheckResult(OK, upstream, f"the clone has every commit, {when}")
    return CheckResult(WARNING, upstream, f"the clone is {plural(behind, 'commit')} behind, {when}. "
                                          f"Run 'git pull' on {UPSTREAM_BRANCH}.")


def general_checks(
    network: bool,
) -> list:
    """Check the clone of slurm-workflows and the commands which every project needs.

    Args:
        network: Fetch origin/main before the clone is compared with it.

    Returns:
        list: The results of the checks.
    """
    results = [check_repository("slurm-workflows", REPOSITORY_DIR), check_upstream(network)]
    results += [check_command(command, hint) for command, hint in GENERAL_COMMANDS.items()]
    results.append(check_micromamba())
    return results


def read_json(
    path: str,
    description: str,
) -> dict:
    with open(path, "r") as myfile:
        try:
            content = json.load(myfile)
        except json.JSONDecodeError as exc:
            raise ValueError(f"The {description} {path} is not valid JSON: {exc}") from exc
    if not isinstance(content, dict):
        raise ValueError(f"The {description} {path} must hold a JSON object.")
    return content


def load_checks(
    path: str,
) -> dict:
    """Read the checks file of a project.

    Args:
        path: Path of the checks file.

    Returns:
        dict: The content of the checks file. The dictionary is empty if the file does not exist.
    """
    if not os.path.isfile(path):
        return {}
    checks = read_json(path, "checks file")

    unknown = sorted(set(checks) - set(CHECKS_KEYS))
    if unknown:
        raise ValueError(f"The checks file {path} has unknown keys {unknown}. Known keys: {list(CHECKS_KEYS)}.")
    for key, kind in (("environments", dict), ("modules", list), ("optional_settings", list),
                      ("rclone_remotes", list), ("servers", dict)):
        if not isinstance(checks.get(key, kind()), kind):
            raise ValueError(f"'{key}' of the checks file {path} must be a JSON "
                             f"{'object' if kind is dict else 'list'}.")
    for name, entry in checks.get("environments", {}).items():
        if not isinstance(entry, dict) or set(entry) - set(ENVIRONMENT_KEYS):
            raise ValueError(f"The environment {name} of the checks file {path} must be an object with the keys "
                             f"{list(ENVIRONMENT_KEYS)}.")
    return checks


def key_differences(
    settings: dict,
    blueprint: dict,
    prefix: str = "",
) -> tuple:
    """Compare the keys of the settings with the keys of the blueprint, also the nested keys.

    Args:
        settings: Content of the settings file.
        blueprint: Content of the blueprint.
        prefix: Path of the nested keys, e.g. 'models.IHC.'.

    Returns:
        tuple of:
            list - the keys of the blueprint which the settings do not have, e.g. 'models.IHC.IHC_v11b'
            list - the keys of the settings which the blueprint does not have
    """
    missing = []
    extra = [f"{prefix}{key}" for key in settings if key not in blueprint]
    for key, value in blueprint.items():
        if key not in settings:
            missing.append(f"{prefix}{key}")
        elif isinstance(value, dict) and isinstance(settings[key], dict):
            nested_missing, nested_extra = key_differences(settings[key], value, f"{prefix}{key}.")
            missing += nested_missing
            extra += nested_extra
    return missing, extra


def is_optional(
    key: str,
    optional_keys: tuple,
) -> bool:
    """Return whether a key of `key_differences()` is an optional key, or a key below one.

    Args:
        key: The key with the path of its parents, e.g. 'repositories.cochlea-stitching'.
        optional_keys: The optional keys in the same format.

    Returns:
        bool: True if the key is optional.
    """
    return any(key == optional or key.startswith(f"{optional}.") for optional in optional_keys)


def check_settings_keys(
    settings: dict,
    blueprint_file: str,
    optional_keys: tuple = OPTIONAL_SETTINGS,
) -> list:
    """Compare the keys of the settings with the blueprint.

    A missing key gives a warning. A missing optional key gives a note, because the code has a default for it.

    Args:
        settings: Content of the settings file.
        blueprint_file: Path of the blueprint.
        optional_keys: The optional keys, with the path of their parents, e.g. 'repositories.cochlea-stitching'.

    Returns:
        list: The results of the check.
    """
    if not os.path.isfile(blueprint_file):
        return [CheckResult(NOTE, "settings keys", f"no blueprint {blueprint_file} to compare with.")]
    try:
        blueprint = read_json(blueprint_file, "blueprint")
    except ValueError as exc:
        return [CheckResult(ERROR, "settings keys", str(exc))]

    missing, extra = key_differences(settings, blueprint)
    optional = [key for key in missing if is_optional(key, optional_keys)]
    required = [key for key in missing if key not in optional]
    if required:
        results = [CheckResult(WARNING, "settings keys", f"missing, see {blueprint_file}: {', '.join(required)}")]
    elif optional:
        results = [CheckResult(OK, "settings keys", "the settings hold every required key of the blueprint")]
    else:
        results = [CheckResult(OK, "settings keys", "the settings hold every key of the blueprint")]
    if optional:
        results.append(CheckResult(NOTE, "settings keys", f"optional, not in the settings: {', '.join(optional)}"))
    if extra:
        results.append(CheckResult(NOTE, "settings keys", f"not in the blueprint: {', '.join(extra)}"))
    return results


def setting_paths(
    settings: dict,
    prefix: str = "",
) -> list:
    """Return the settings whose value is an absolute path, also the nested ones.

    `repositories` is left out, because `check_repository()` checks it.

    Args:
        settings: Content of the settings file, or a nested part of it.
        prefix: Path of the nested keys, e.g. 'models.IHC.'.

    Returns:
        list: Pairs of the key, e.g. 'models.IHC.IHC_v11b', and the path.
    """
    paths = []
    for key, value in settings.items():
        if not prefix and key == "repositories":
            continue
        if isinstance(value, dict):
            paths += setting_paths(value, f"{prefix}{key}.")
        elif isinstance(value, str) and value.startswith(("/", "~")):
            paths.append((f"{prefix}{key}", value))
    return paths


def check_setting_paths(
    settings: dict,
) -> list:
    """Check that each path of the settings exists.

    Returns:
        list: One result for all existing paths, and one error for each missing path.
    """
    paths = setting_paths(settings)
    missing = [(key, path) for key, path in paths if not os.path.exists(os.path.expanduser(path))]
    results = [CheckResult(ERROR, f"path {key}", f"{path} does not exist") for key, path in missing]
    if len(paths) > len(missing):
        existing = plural(len(paths) - len(missing), "path")
        results.insert(0, CheckResult(OK, "paths", f"{existing} of the settings exist"))
    return results


def template_requirements(
    template_dir: str,
) -> tuple:
    """Return the environments and the modules which the templates of a project use.

    Args:
        template_dir: Template folder of the project.

    Returns:
        tuple of:
            dict - each environment, as written in the templates, e.g. '<cochlea-net_environment>', with the
                   steps which activate it
            dict - each module with the steps which load it
    """
    environments = {}
    modules = {}
    for step in template_names(template_dir):
        with open(os.path.join(template_dir, f"{step}{TEMPLATE_SUFFIX}"), "r") as myfile:
            for line in myfile:
                match = ACTIVATE_PATTERN.match(line)
                if match:
                    environments.setdefault(match.group(1), set()).add(step)
                match = MODULE_PATTERN.match(line)
                if match:
                    for name in match.group(1).split("#")[0].split():
                        # A shell variable or an option is no module name.
                        if "$" not in name and not name.startswith("-"):
                            modules.setdefault(name, set()).add(step)
    return environments, modules


def resolve(
    value: str,
    placeholder_values: dict,
) -> tuple:
    """Fill the `<key>` placeholders of a value of a template or of the checks file.

    Returns:
        tuple of:
            str - the filled value
            set - the placeholders which have no setting
    """
    filled, missing = fill_placeholders([value], placeholder_values)
    return filled[0], missing


def missing_setting(
    label: str,
    missing: set,
) -> CheckResult:
    return CheckResult(ERROR, label, f"the settings have no key {', '.join(sorted(missing))}")


def check_environment(
    name: str,
    commands: list,
    imports: list,
    steps: set,
) -> CheckResult:
    """Check that a micromamba environment exists and holds the commands and the imports.

    Args:
        name: Name or path of the environment.
        commands: Commands which the environment must give.
        imports: Python modules which the environment must give.
        steps: The templates which activate the environment.

    Returns:
        CheckResult: The result of the check.
    """
    label = f"environment {name}"
    executable = micromamba_executable()
    if executable is None:
        return CheckResult(ERROR, label, "micromamba was not found.")

    option = "-p" if os.sep in name else "-n"
    names = json.dumps({"commands": commands, "imports": imports})
    try:
        result = run([executable, "run", option, name, "python", "-c", ENVIRONMENT_SNIPPET, names],
                     ENVIRONMENT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return CheckResult(ERROR, label, f"micromamba gave no answer after {ENVIRONMENT_TIMEOUT} s.")
    except OSError as exc:
        return CheckResult(ERROR, label, f"micromamba could not be run: {exc}")
    if result.returncode != 0:
        return CheckResult(ERROR, label, last_line(result.stderr) or f"micromamba ended with {result.returncode}.")
    try:
        report = json.loads(last_line(result.stdout))
    except ValueError:
        return CheckResult(ERROR, label, f"unexpected output of micromamba: {last_line(result.stdout)}")

    parts = [f"Python {report['python']}"]
    if commands:
        parts.append(plural(len(commands), "command"))
    if imports:
        parts.append(plural(len(imports), "import"))
    if steps:
        parts.append(f"used by {plural(len(steps), 'template')}")
    missing = [f"command {command}" for command in report["commands"]] + [f"import {module}"
                                                                          for module in report["imports"]]
    if missing:
        return CheckResult(ERROR, label, f"{', '.join(parts)}. Missing: {', '.join(missing)}")
    return CheckResult(OK, label, ", ".join(parts))


def check_module(
    name: str,
    steps: set,
) -> CheckResult:
    label = f"module {name}"
    used = f"used by {plural(len(steps), 'template')}" if steps else "named in the checks file"
    try:
        result = run_in_shell(f"module is-avail {shlex.quote(name)}")
    except subprocess.TimeoutExpired:
        return CheckResult(ERROR, label, f"'module is-avail' gave no answer after {SHELL_TIMEOUT} s.")
    except OSError as exc:
        return CheckResult(ERROR, label, f"bash could not be run: {exc}")
    if result.returncode == 127:
        return CheckResult(ERROR, label, f"the command 'module' is not available, {used}")
    if result.returncode != 0:
        return CheckResult(ERROR, label, f"not available, {used}")
    return CheckResult(OK, label, used)


def check_rclone_remote(
    location: str,
    network: bool,
) -> CheckResult:
    """Check that the rclone config holds a remote, and that rclone can list its bucket.

    Args:
        location: The remote and the bucket in the form 'remote:bucket'.
        network: List the bucket.

    Returns:
        CheckResult: The result of the check.
    """
    remote = location.split(":")[0]
    label = f"rclone remote {remote}"
    config_file = rclone_config_file()
    if remote not in rclone_config_remotes():
        return CheckResult(ERROR, label, f"the rclone config {config_file} has no remote '{remote}'. "
                                         "See doc/hpc_02_data_transfer.md.")
    if not network:
        return CheckResult(OK, label, f"in {config_file}, {location} not listed (--no-network)")

    cmd = ["rclone", "lsf", "--max-depth", "1", location]
    try:
        if shutil.which("rclone") is not None:
            result = run(cmd, SHELL_TIMEOUT)
        else:
            result = run_in_shell(f"module load {RCLONE_MODULE} && {' '.join(shlex.quote(part) for part in cmd)}")
    except subprocess.TimeoutExpired:
        return CheckResult(ERROR, label, f"in {config_file}, but 'rclone lsf {location}' gave no answer after "
                                         f"{SHELL_TIMEOUT} s.")
    except OSError as exc:
        return CheckResult(ERROR, label, f"rclone could not be run: {exc}")
    if result.returncode != 0:
        return CheckResult(ERROR, label, f"in {config_file}, but 'rclone lsf {location}' failed: "
                                         f"{last_line(result.stderr)}")
    return CheckResult(OK, label, f"in {config_file}, rclone lists {location}")


def server_address(
    address: str,
) -> tuple:
    """Return the host and the port of a URL or of an address 'host:port'.

    A URL without a port gives the default port of its scheme, e.g. 443 for https.

    Args:
        address: A URL or an address 'host:port'.

    Returns:
        tuple of: str - the host, int - the port
    """
    if "://" in address:
        parts = urlsplit(address)
        port = parts.port or DEFAULT_PORTS.get(parts.scheme)
        host = parts.hostname
    else:
        host, _, port = address.rpartition(":")
        port = int(port) if port.isdigit() else None
    if not host or port is None:
        raise ValueError(f"{address} is no URL and not in the format host:port.")
    return host, port


def check_server(
    name: str,
    address: str,
    network: bool,
) -> CheckResult:
    label = f"server {name}"
    try:
        host, port = server_address(address)
    except ValueError as exc:
        return CheckResult(ERROR, label, str(exc))
    if not network:
        return CheckResult(NOTE, label, f"{host}:{port} not checked (--no-network)")

    try:
        with socket.create_connection((host, port), timeout=SERVER_TIMEOUT):
            pass
    except socket.timeout:
        return CheckResult(ERROR, label, f"{host}:{port} gave no answer after {SERVER_TIMEOUT} s on "
                                         f"{socket.gethostname()}")
    except OSError as exc:
        return CheckResult(ERROR, label, f"{host}:{port} cannot be reached from {socket.gethostname()}: {exc}")
    return CheckResult(OK, label, f"{host}:{port} can be reached")


def project_checks(
    project: str,
    settings_file: str = None,
    network: bool = True,
    template_dir: str = None,
    checks_path: str = None,
) -> list:
    """Check the setup of a project.

    Args:
        project: Name of the project.
        settings_file: Settings file, or None for `project_settings/<project>.json`.
        network: Check the servers and list the buckets of the rclone remotes.
        template_dir: Template folder, or None for `templates/<project>/`.
        checks_path: Checks file, or None for `project_settings/<project>.checks.json`.

    Returns:
        list: The results of the checks. Without a valid settings file, only the error of the settings file.
    """
    settings_file = settings_file or project_settings_file(project)
    template_dir = template_dir or os.path.join(TEMPLATE_ROOT, project)
    checks_path = checks_path or checks_file(project)

    if not os.path.isfile(settings_file):
        return [CheckResult(ERROR, "settings file", f"{settings_file} not found. Copy "
                                                    f"{blueprint_settings_file(project)} to {settings_file} and "
                                                    "adapt the values to your account.")]
    try:
        settings = load_settings(settings_file)
    except ValueError as exc:
        return [CheckResult(ERROR, "settings file", str(exc))]

    results = [CheckResult(OK, "settings file", settings_file)]
    try:
        checks = load_checks(checks_path)
    except ValueError as exc:
        results.append(CheckResult(ERROR, "checks file", str(exc)))
        checks = {}

    optional_keys = OPTIONAL_SETTINGS + tuple(checks.get("optional_settings", []))
    results += check_settings_keys(settings, blueprint_settings_file(project), optional_keys)
    results += check_setting_paths(settings)

    untracked_files_dirty = settings.get("untracked_files_dirty", False)
    results += [check_repository(name, path, untracked_files_dirty)
                for name, path in job_repositories(settings).items() if name != "slurm-workflows"]

    placeholder_values = settings_to_placeholders(settings)
    template_environments, template_modules = template_requirements(template_dir)

    # Two settings can name the same environment, which is checked once.
    environments = {}
    declared = checks.get("environments", {})
    for value in list(template_environments) + [value for value in declared if value not in template_environments]:
        name, missing = resolve(value, placeholder_values)
        if missing:
            results.append(missing_setting(f"environment {value}", missing))
            continue
        entry = environments.setdefault(name, {"commands": [], "imports": [], "steps": set()})
        entry["steps"] |= template_environments.get(value, set())
        for key in ENVIRONMENT_KEYS:
            entry[key] += [item for item in declared.get(value, {}).get(key, []) if item not in entry[key]]
    results += [check_environment(name, entry["commands"], entry["imports"], entry["steps"])
                for name, entry in environments.items()]

    modules = dict(template_modules)
    for value in checks.get("modules", []):
        modules.setdefault(value, set())
    for value, steps in modules.items():
        name, missing = resolve(value, placeholder_values)
        results.append(missing_setting(f"module {value}", missing) if missing else check_module(name, steps))

    for value in checks.get("rclone_remotes", []):
        location, missing = resolve(value, placeholder_values)
        results.append(missing_setting(f"rclone remote {value}", missing) if missing
                       else check_rclone_remote(location, network))

    for name, value in checks.get("servers", {}).items():
        address, missing = resolve(value, placeholder_values)
        results.append(missing_setting(f"server {name}", missing) if missing else check_server(name, address, network))

    return results


def format_block(
    title: str,
    results: list,
) -> str:
    width = max(len(result.name) for result in results)
    lines = [title] + [f"  {result.status:<8} {result.name:<{width}}  {result.detail}" for result in results]
    return "\n".join(lines)


def print_info(
    projects: list,
    settings_file: str = None,
    network: bool = True,
) -> tuple:
    """Print the version, the general checks and the checks of each project.

    Args:
        projects: Names of the projects to check.
        settings_file: Settings file of the only project, or None for the default of each project.
        network: Run the checks which need the network.

    Returns:
        tuple of int: the number of errors and the number of warnings.
    """
    print("\n".join(general_info()))
    results = general_checks(network)
    print("\n" + format_block("General", results))
    for project in projects:
        project_results = project_checks(project, settings_file, network)
        print("\n" + format_block(f"Project {project}", project_results))
        results += project_results

    errors = sum(result.status == ERROR for result in results)
    warnings = sum(result.status == WARNING for result in results)
    return errors, warnings
