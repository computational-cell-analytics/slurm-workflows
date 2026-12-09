# Changelog

Each version of slurm-workflows has one section, the newest first.
The headings of a section set the minimum version increase, see [Versioning](CONTRIBUTING.md#versioning).

## 0.1.0 - 2026-12-09

### Added

- Versioning with [Semantic Versioning 2.0.0](doc/semver.md). The version is `__version__` in
  `slurm_workflows/__init__.py`.
- This changelog. The changes before 0.1.0 are in the pull requests #1 to #37.
- `tools/check_version.py` checks the version increase in GitHub Actions, for each pull request and each push to
  `main`.
- `metadata.json` records `slurm_workflows_version`, the version which submitted the job.
