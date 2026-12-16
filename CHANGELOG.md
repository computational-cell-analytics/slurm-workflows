# Changelog

Each version of slurm-workflows has one section, the newest first.
The headings of a section set the minimum version increase, see [Versioning](CONTRIBUTING.md#versioning).

## 0.6.0 - 2026-12-16

### Changed

- The segment steps read the watershed parameter file under the name which the grid search of cochlea-net writes:
  the checkpoint without its extension, with `_best_params.json`. For a model folder, the checkpoint is `best.pt`, so
  the file stays `best_best_params.json`. For a model file `<name>.pt`, the file is `<name>_best_params.json` next to
  it. Before, the deployment looked for `best_best_params.json` inside the path of a model file, and the job got the
  defaults.
- `segment_IHC` gives a note if a default replaces a watershed value of the model, because the watershed parameter
  file or the model does not exist. The note lists the default values.

### Fixed

- The deployment stops with an error if the watershed parameter file does not exist, but a file with a similar name
  does, e.g. `best_best_params.txt` in the model folder. A grid search with the model folder as its model writes
  such a file: `<model folder>_best_params.json` next to the folder, or `_best_params.json` in it for a path which
  ends in `/`. Before, the job got the defaults of the group without a message.

## 0.5.1 - 2026-12-11

### Fixed

- `mobie_transfer_segmentation` transfers the OME-Zarr with `rclone sync` instead of `rclone copyto`. A rerun of a
  segmentation with the same name now removes the chunks of the earlier result from the S3 bucket. Before, a chunk
  which is empty in the new result kept the labels of the earlier result.

## 0.5.0 - 2026-12-10

### Breaking

- `add_s3_dataset.py --source` needs `--service-endpoint`. The S3 copy of each source with OME-Zarr data gets the
  `ome.zarr.s3` entry with the `s3Address` `<service_endpoint>/<bucket>/<dataset>/<relativePath>`, as
  `mobie.add_remote_metadata` writes it. The local `dataset.json` does not change.

### Changed

- The templates `mobie_transfer_segmentation` and `mobie_transfer_dataset` do not run `mobie.add_remote_metadata`
  any more, so the local `dataset.json` gets no `ome.zarr.s3` entry. The S3 `dataset.json` gets it from
  `add_s3_dataset.py`. The three transfer templates give it `-e <service_endpoint>`.
- The checks file of cochlea-net does not check the command `mobie.add_remote_metadata` any more.
- `mobie_transfer_dataset` does not change the local `dataset.json` any more. `add_s3_dataset.py --source` sets the
  upper contrast limit 65535 of an image view to 1400 in the S3 copy.

### Fixed

- Two transfer jobs at the same time do not fail any more. `mobie.add_remote_metadata` rewrote the `dataset.json`
  of every dataset of the local MoBIE project, which took up to 3 min. A second transfer job could read a file
  during the rewrite, and failed with `JSONDecodeError: Expecting value`. A rewrite could also remove a source which
  a `mobie_add_*` job of another cochlea added at the same time.
- `add_s3_dataset.py` reads a truncated local JSON file again, up to 5 times, 2 s apart, because `mobie` writes in
  place. The last error names the file. `--generate local` writes `project.json` through a temporary file.

## 0.4.0 - 2026-12-10

### Changed

- The templates `object_measures_SGN` and `object_measures_IHC` remove the background mask
  `<measure_name>_bg-mask.zarr` after the upload of the table. A job which stops earlier keeps the mask, so that
  its next run does not compute it again.

## 0.3.0 - 2026-12-10

### Added

- The command `slurm_wf.info` (`scripts/info.py`) prints the version of slurm-workflows and checks the setup: the
  clone and its distance to `origin/main`, the commands of the cluster, and for each project the settings file,
  the keys of the blueprint, the paths, the git repositories, the micromamba environments, the modules, the rclone
  remotes and the servers. `--no-network` skips the checks which need the network. A missing key of the blueprint
  gives a warning. A missing optional key, e.g. `archive_dir` or `untracked_files_dirty`, gives a note.
- The optional checks file `project_settings/<project>.checks.json` names the requirements of a project which the
  templates and the settings do not give: the commands and imports of each environment, more modules, the rclone
  remotes and the servers. Its key `optional_settings` names the optional keys of the project. The file of
  cochlea-net checks the commands of cochlea-net and MoBIE, the rclone remote, the S3 endpoint and UKON. Its
  optional keys are `mobie_project`, `bigstitcher_spark_jar`, `repositories.cochlea-stitching` and the model
  groups `models.SGN`, `models.IHC` and `models.Synapses`, so a missing model gives a note.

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
