# Contributing

## Naming convention

Sbatch scripts follow the format `<date>_sbatch_<suffix>.<ext>` with the date in format `yyyy-mm-dd`,
e.g. `2025-03-19_sbatch_apply_unet.sbatch`. All files connected to one job share the same date and
suffix. Archive folders use the shorter format `<date>_<suffix>` (without the `sbatch` infix).

The keys of `metadata.json` are lower case with underscores, e.g. `job_name` and `reportseff`.

## The `sys.path` shim

A Python script in `scripts/` reaches `slurm_workflows/` through a `sys.path` shim, so every
command works without an install step. The script only calls its function of
`slurm_workflows/cli.py`. Put new logic in the package, not in the script:

```python
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from slurm_workflows.cli import main_deploy  # noqa: E402

if __name__ == "__main__":
    main_deploy()
```

A new command needs a function `main_<command>` in `slurm_workflows/cli.py`, an entry in
`console_scripts` of `setup.py`, and a wrapper script. A command which only one project uses goes
into `slurm_workflows/projects/<project>/cli.py`. Use hyphens in long options, e.g. `--archive-dir`.

## Project code

The code which only one project uses lives in `slurm_workflows/projects/<project>/`, with `_` for a
`-` of the project name. Its `deployment.py` defines the functions of the contract which differ from
`slurm_workflows/projects/default.py`, see [Create a new project](doc/new_project.md).

## Python version

The login node of the cluster runs Python 3.6, so the scripts must stay compatible with it.
Do not use a later feature, for example:

- `subprocess.run(capture_output=..., text=...)`. Use `stdout=subprocess.PIPE`,
  `stderr=subprocess.PIPE` and `universal_newlines=True`, which work in every version.
- a builtin generic in an annotation, such as `list[str]`. Use a bare `list` or `typing.List`.
- the walrus operator, a dataclass, or `datetime.fromisoformat`.

## Imports

All imports at the top of the file, never inside functions. A script in `scripts/` puts the
`sys.path` shim between the stdlib imports and the `slurm_workflows` imports.

## Quotes

Double quotes `"` throughout, for both strings and f-strings.

## Docstrings

Google style with `Args:` and `Returns:` sections. One-line summary, blank line, then body.

```python
def read_repository_file(
    repository_file: str,
) -> dict:
    """Read a repository file.

    Each line holds a repository name and a path, separated by a tab. The path can contain spaces.

    Args:
        repository_file: Path of the repository file.

    Returns:
        dict: Dictionary mapping repository names to their local paths.
    """
```

## Linting

Flake8 with a maximum line length of 120. Run:

```bash
python -m flake8 --isolated --max-line-length=120 .
```

## Tests

The tests replace `sbatch`, `reportseff`, `micromamba` and `rclone` with stubs, so they run on any machine:

```bash
python -m unittest discover -s test
```

Run them with Python 3.6 too, before a change reaches the cluster.

## Versioning

slurm-workflows uses [Semantic Versioning 2.0.0](doc/semver.md). The version is `__version__` in
`slurm_workflows/__init__.py`. `setup.py` reads it, and `metadata.json` records it as `slurm_workflows_version`.
Each version has a section in [CHANGELOG.md](CHANGELOG.md).

### The public API

The public API has these parts:

- the commands and scripts, and their options
- the keys of the settings file, of the blueprint and of the parameter file
- the templates, placeholders and pipelines of each project: the jobs which they submit, and the names of their output
- the layout of an archive folder and the keys of `metadata.json`
- the project module contract, see [Create a new project](doc/new_project.md)

The other Python functions of `slurm_workflows` are not part of the public API.

A change in one of these paths needs a new version: `slurm_workflows/`, `scripts/`, `templates/`, `pipelines/`,
`project_settings/` and `setup.py`. A change in another path, e.g. `doc/`, `test/` or `tools/`, does not need one.
`API_DIRS` and `API_FILES` of `tools/check_version.py` hold the same list.

### The version increase

Add a section for the new version to the top of `CHANGELOG.md`. Give it one or more headings, and give each heading
one or more entries. The headings set the minimum increase:

| Heading | Use | Increase before 1.0.0 | Increase from 1.0.0 |
|---|---|---|---|
| `### Breaking` | A change which is not backward compatible, e.g. a removed option or a renamed key of `metadata.json` | MINOR | MAJOR |
| `### Added` | New functionality, e.g. a command, an option or a template | MINOR | MINOR |
| `### Changed` | A backward compatible change of a behavior or a default, or a deprecation | MINOR | MINOR |
| `### Fixed` | A fix of incorrect behavior, e.g. a wall time which is too short | PATCH | PATCH |

The kind of a change sets the increase, not its scope. A change which affects only one project, e.g. a template in
`templates/cochlea-net/`, gets the same increase as a change of the shared code.

```markdown
## 0.2.0 - YYYY-MM-DD

### Added

- The parameter `synapse_threshold` sets the detection threshold of `detect_synapses`.

### Fixed

- The wall time of `apply_synapses` for mice is 00:12:00, because the v12 ensemble predicts longer.
```

Major version 0 is for initial development, so a breaking change increases only the minor version.
Version 1.0.0 comes when the public API is stable and other users depend on it.

- A pull request which changes the public API increases the version once. A direct push to `main` also needs a
  new version.
- Increase the version by one step, e.g. from 0.1.0 to 0.1.1, 0.2.0 or 1.0.0. A larger step than the headings need
  is permitted.
- Do not change the code of a version after it is on `main`. A fix gets a new version.
- Two open pull requests both change `__version__` and `CHANGELOG.md`, so the second one gets a merge conflict.
  Give it the next version.
- Copy the section of `CHANGELOG.md` into the description of the pull request, see
  `.github/pull_request_template.md`.

### The version check

GitHub Actions runs `tools/check_version.py` for each pull request and each push to `main`. Run it before you open a
pull request:

```bash
git fetch
python tools/check_version.py
```

The tool compares the working tree with `origin/main`. Use `--base` for another commit.

A pull request to `main` needs the status check `check_version`. For a direct push to `main`, the check runs after
the push, so run the tool before the push.
