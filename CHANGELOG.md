# Changelog

Each version of slurm-workflows has one section, the newest first.
The headings of a section set the minimum version increase, see [Versioning](CONTRIBUTING.md#versioning).

## 0.2.0 - 2026-12-10

### Added

- The templates `object_measures_SGN` and `object_measures_IHC` measure every instance of a segmentation in the S3
  bucket and copy the table next to its `default.tsv`. They need cochlea-net `9fe37fe` or later.
- The parameter `measure_stains` gives one job per stain. The default is the stain of the group.
- The placeholders `<measure_stain>` and `<measure_name>`. A template with `<measure_stain>` gives one job per stain.
- The function `split_job()` of the project module contract splits one job of `--input` into independent jobs.
- `metadata.json` records `measure_stain` of an object measures job.

## 0.1.0 - 2026-12-09

### Added

- Versioning with [Semantic Versioning 2.0.0](doc/semver.md). The version is `__version__` in
  `slurm_workflows/__init__.py`.
- This changelog. The changes before 0.1.0 are in the pull requests #1 to #37.
- `tools/check_version.py` checks the version increase in GitHub Actions, for each pull request and each push to
  `main`.
- `metadata.json` records `slurm_workflows_version`, the version which submitted the job.
