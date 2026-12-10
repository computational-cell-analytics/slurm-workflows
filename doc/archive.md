# The archive and the efficiency analysis

Each submitted job gets an archive folder with its sbatch script, its JobIDs, its environment and its
metadata.
The archive makes a run reproducible.
It is also the data of the efficiency analysis: how well a job used the requested resources, and how
many core hours a project spent.

## Why an archive folder

Slurm gives each job a unique JobID.
But the number tells nothing about the job, and one task often runs several times before the result
is good.
So each job has a date and a suffix.
Every file of a job uses the format `<date>_<middle>_<suffix>.<ext>`, with the date as `YYYY-MM-DD`
and a middle part of one word, e.g. `2025-03-19_sbatch_apply_unet.sbatch` and
`2025-03-19_log_apply_unet.txt`.
The archive folder of the job is `<archive_dir>/<date>_<suffix>/`.
Archive folders can also be in subdirectories of `<archive_dir>`.
The commands take each directory with `metadata.json`, or with `log.txt` and `previous/`, as an archive
folder. The second case is an archiving which failed before the metadata.

## The archive folder

The archive directory is the folder which holds the archive folders.
`scripts/deploy.py` takes it from `--archive-dir`, else from `archive_dir` of the settings file.
The archive directory must exist.
A missing archive directory gives a warning, which stops `--submit` unless `--force` is given.

```
<archive_dir>/
└── <date>_<suffix>/
    ├── sbatch.sbatch       # the submitted sbatch script
    ├── log.txt             # one JobID per line, the latest last
    ├── metadata.json       # see below
    ├── environment.yml     # the export of the micromamba environment of the job
    ├── pip_freeze.txt      # the pip packages of the environment, with the git commit of a git install
    └── previous/
        └── <jobid>/        # the files of a replaced JobID, except log.txt
```

A second submission on the same day uses the same archive folder.
Its JobID is added to `log.txt`, and the files of the replaced JobID move to `previous/<jobid>/`.
So the top level holds the files of the latest JobID, and each earlier JobID keeps its own script,
environment and metadata.
`pip_freeze.txt` leaves out editable installs and conda packages. A tracked repository records the commit of an
editable install, and `environment.yml` records the conda packages.
`environment.yml` and `pip_freeze.txt` are missing if the job activates no micromamba environment, see
[Create a template](new_template.md#4-activate-a-micromamba-environment).
`mockup_example/YYYY-MM-DD_train/` is a complete example.

## The keys of metadata.json

The keys are lower case with underscores.

| Key | Source | Content |
|---|---|---|
| `date`, `task` | Name of the archive folder | The date and the suffix of the job |
| `academic_id`, `hpc_user` | Settings file | The person who ran the job. Left out if empty |
| `job_name`, `runtime`, `partition`, `gpu`, ... | `#SBATCH` lines | See [the #SBATCH forms](new_template.md#3-keep-the-sbatch-lines-which-the-archive-reads) |
| `jobid` | `log.txt` | The latest JobID |
| `reportseff` | `reportseff` | One entry per job or array task: `jobid`, `state`, `elapsed`, `time_eff`, `cpu_eff`, `mem_eff`. A task of an array which never started has a JobID such as `<jobid>_[9]`. An entry with the state `UNTRACKED` also has `last_state`, see update_metadata.py |
| `repositories` | `git` | One entry per repository: `repo_name`, `repo_version` (the git hash), `status` (`clean`, `untracked` or `dirty`) |
| `slurm_workflows_version` | `slurm_workflows/__init__.py` | The version of slurm-workflows which submitted the job, see [CHANGELOG.md](../CHANGELOG.md). It changes together with the git hash of slurm-workflows. Archives from before version 0.1.0 do not have this key |
| `environment_hash` | `environment.yml`, `pip_freeze.txt` | The sha256 hash of the package list: the dependencies of `environment.yml` and `pip_freeze.txt`. Jobs with the same packages have the same hash, also in a renamed or cloned environment |
| `project` | Deploy step | The project, e.g. `cochlea-net` |
| `cochlea` | Deploy step | cochlea-net only: the full name of the cochlea, e.g. `M_AMD_000137_L`. The name of the archive folder holds only a short form, e.g. `MAMD137L` |
| `stains` | Deploy step | cochlea-net only, for a job with a group: the stain of each group of `models`, e.g. `{"IHC": "Vglut3"}`. It also names a default stain, which the name of the archive folder leaves out |
| `models` | Deploy step | cochlea-net only, for a job with a group: the key of `models` in the settings file of each model which the job uses, e.g. `{"IHC": "IHC_v11b"}`. A synapse job also names its IHC model, e.g. `{"Synapses": "synapse_v3", "IHC": "IHC_v11b"}` |
| `measure_stain` | Deploy step | cochlea-net object measures only: the measured stain, e.g. `Otof`. The name of the archive folder holds it too |
| `pipeline` | Deploy step | Only for a step of a pipeline: `name` of the pipeline, `run` (the JobID of the first step of the deploy call), `step` and `of` (the number of the step and of all steps of the deploy call), `step_name` (the template, e.g. `segment_IHC`), `start_at` (after `--start-at`), `depends_on` (the JobID of the previous step), and `failed_at`, see update_metadata.py |
| `slurm_output` | Slurm output file | One entry per output file: `file`, `array_index` of an array task, `submitted`, `started`, `ended`, `elapsed_min`, `limit_min`, `cpus`, `nodes`, `core_hours`, `elapsed_sec` (from `started` to `ended`), `exit_code` (if the job printed it), `state` and `error` (if the output shows them), see [the format of a slurm output file](#the-format-of-a-slurm-output-file) |
| `backfilled` | `update_metadata.py --backfill` | `true` if `--backfill` created the metadata. Such metadata holds only `date`, `task`, `jobid`, `reportseff` and `slurm_output`, and `cochlea` after `add_processing_metadata.py` |

`add_processing_metadata.py` adds `cochlea`, `stains` and `models` to an older job, see
[The processing keys of an older job](#the-processing-keys-of-an-older-job).

The archive records the git hash of slurm-workflows, of each entry of `repositories` in the
settings file, and of each repository of `--repository-file`.
A repository with uncommitted changes has the status `dirty`, so its hash does not give the exact
code.
A dirty repository stops the submission, unless `--allow-dirty` is given. `--force` does not override
this. With `untracked_files_dirty` set to true, repositories with untracked files also count as dirty.

## The workflow

1. `scripts/deploy.py --submit` submits the jobs and writes the archive folders.
   At this time, the efficiency report shows the state `PENDING`.
2. After the jobs ended, update the archive:
   ```bash
   python scripts/update_metadata.py --slurm-dir <folder of slurm-<jobid>.out> <archive_dir>
   ```
   `reportseff` lists a job for 365 days after its end.
   Update the archive before the slurm output files are deleted.
3. Print the efficiency summary, and write one row per job to a table:
   ```bash
   python scripts/summary.py --output jobs.xlsx --since 2026-01-01 <archive_dir>
   ```

`reportseff` lists only the jobs of the user who runs it, and only of the cluster of the login node.
So run the update as the HPC user who submitted the jobs, on the same cluster.
If `reportseff` is missing, run `module load py-reportseff`.
Without `reportseff`, the commands print a warning and record no report.

`--slurm-dir` is the folder of the files `slurm-<jobid>.out`.
Slurm writes them into the directory where the deploy step ran, unless `#SBATCH -o` names another
file.
The core hours come only from these files.
Without `--slurm-dir`, the command searches the archive folder of each job.
For a job array, `#SBATCH -o` needs `slurm-%A_%a.out`, because `%j` is the JobID of the task.

## update_metadata.py

```bash
python scripts/update_metadata.py [--pattern <text>] [--slurm-dir <dir>] [--general] [--sbatch] [--backfill] \
    <archive_dir>
```

The command always refreshes the efficiency report of a job if the report is empty or has a task
which is not final, e.g. `PENDING`, `RUNNING` or `UNTRACKED`.
The final states are `COMPLETED` and the failed states, e.g. `FAILED`, `TIMEOUT` or `CANCELLED`.
All updates also cover the replaced JobIDs in `previous/<jobid>/`.

The Slurm database of GWDG purges a job 365 days after its end.
So the command does not query a job whose `date` is more than 372 days old.
The 7 extra days cover the time from the submission to the end of a job.

If `reportseff` does not list a job, e.g. after the purge, the job keeps its report.
Each task which is not final gets the state `UNTRACKED`, and `last_state` keeps its old state.
The command prints a warning with each JobID of the last 365 days which `reportseff` does not list.

A step of a pipeline starts only after its previous step completed (`afterok`).
If a step fails, Slurm cancels the later steps before they start.
`reportseff` lists such a step as `CANCELLED` with the elapsed time `00:00:00`.
The command follows `depends_on` back and adds `failed_at` to the `pipeline` entry of the step: the
`jobid`, the `step` and the `state` of the first step which failed.
This needs no `reportseff`, and the command does not refresh a step with `failed_at` again.
A step which was cancelled by hand before it started gets no `failed_at`, because it is itself the
step which failed.

The options add more updates:

| Option | Update |
|---|---|
| `-p`, `--pattern` | Update only the archive folders whose path relative to `<archive_dir>` contains this text. The text can hold wildcards |
| `-s`, `--slurm-dir` | Add `slurm_output` from the files `slurm-<jobid>.out` and `slurm-<jobid>_<array_index>.out` of this folder. Without this option, the archive folder of each job is searched |
| `--general` | Correct `date` and `task` from the name of the archive folder. Replace an efficiency report of another JobID. Add `run` and `step_name` to the `pipeline` entry of a step from before 2026-11: `run` from the chain of `depends_on`, `step_name` from the folder name and the templates of `project` |
| `--sbatch` | Copy the `#SBATCH` values of `sbatch.sbatch` into the metadata again. A folder without `sbatch.sbatch` is skipped |
| `--backfill` | Create `previous/<jobid>/metadata.json` for each earlier JobID of `log.txt` without metadata, e.g. in an archive folder from before `previous/<jobid>/`. The refresh adds the efficiency report, and `--slurm-dir` the core hours |

The command skips an unreadable `metadata.json` with a warning.

### The format of a slurm output file

The cluster writes a section `Job Information` at the end of each slurm output file.
`--slurm-dir` reads this section:

```
============ Job Information ===================================================
Submitted: 2026-06-11T15:40:09
Started:   2026-06-11T15:57:46
Ended:     2026-06-11T17:42:12
Elapsed: 105 min, Limit: 120 min, Difference: 15 min
CPUs: 2, Nodes: 1
Estimated credit Consumption: 262.50 core-hours
================================================================================
```

The section holds no exit code.
The templates therefore print it with a trap, see
[Create a template](new_template.md#5-print-the-exit-code-of-the-job):

```
Exit code of the job: 1
```

`--slurm-dir` also reads the output of the job before the section.
The first rule which matches gives `state`, and `error` holds the line which shows it:

1. A line of slurmstepd which cancels the job, e.g.
   `slurmstepd: error: *** JOB 123 ON ggpu202 CANCELLED AT 2026-11-04T00:00:32 DUE TO TIME LIMIT ***`:
   `TIMEOUT` for `TIME LIMIT`, `PREEMPTED` for `PREEMPTION`, `NODE_FAIL` for `NODE FAILURE`, else
   `CANCELLED`.
2. An `oom_kill` event: `OUT_OF_MEMORY`.
3. An elapsed time of at least the time limit: `TIMEOUT`.
4. The exit code 0: `COMPLETED`.
5. A last line of the output which shows an error: `FAILED`.
   Such a line is the guard line `Missing input of the job:`, a line which starts with `ERROR:`, an
   error of bash (`slurm_script: line <n>:`), or a Python exception after a traceback.
6. Another exit code: `FAILED`.

Without a match, the entry has no `state`.
The efficiency report of `reportseff` is the main source of the state.

## summary.py

```bash
python scripts/summary.py [--output <file>] [--pattern <text>] [--since <date>] [--until <date>] \
    [--state <s1,s2>] [--partition <p1,p2>] [--all-jobids] <archive_dir>
```

The command only reads the archive.

| Option | Purpose |
|---|---|
| `-o`, `--output` | Write one row per job to this file, ordered by date, task and JobID. A `.xlsx` file needs openpyxl. Any other suffix gives a TSV file |
| `-p`, `--pattern` | Use only the archive folders whose path relative to `<archive_dir>` contains this text |
| `--since`, `--until` | First and last `date`, `YYYY-MM-DD`. Both are inclusive |
| `--state` | Keep a job if one of its tasks has one of these states in the efficiency report or in `slurm_output`, e.g. `COMPLETED,TIMEOUT` |
| `--partition` | Keep a job of one of these partitions, e.g. `grete:shared,standard96` |
| `--all-jobids` | Also summarize the replaced JobIDs in `previous/<jobid>/` |

The terminal summary gives the average CPU, memory and time efficiency over the finished tasks of
all jobs.
An array job with 10 tasks counts 10 times.
Only a task in a final state counts, see update_metadata.py.
A task which was cancelled before it started, with the elapsed time `00:00:00`, does not count.
The core hours are summed per job, then averaged over the jobs.
A folder without `metadata.json` does not count.

The table has these columns: `date`, `task`, `jobid`, `replaced` (`True` for a JobID of
`previous/<jobid>/`), `job_name`, `partition`, `gpu`, `cpus_per_task`, `memory_per_node`, `runtime`,
`project`, `cochlea`, `stains` and `models` (the values of each entry, e.g. `synapse_v3, IHC_v11b`),
`pipeline` and `run` (the name and the run of the pipeline), `tasks` (the number of report
entries), `state` (the different states of the report), `slurm_state` (the different states of
`slurm_output`), the mean `cpu_eff`, `mem_eff` and `time_eff` of the finished tasks as numbers
without `%`, and the sum of `core_hours`.
A missing value gives an empty cell.

## Archive a job by hand

`scripts/deploy.py --submit` does these steps for every job.
Use the scripts to archive a job which was submitted without the deploy step.
The examples use the mockup and a new archive directory `my_archive/`.
Create it first, because the scripts need an existing archive directory:

```bash
mkdir my_archive
```

1. `scripts/submit_job.py` submits an sbatch script and adds the JobID to the log file
   `<date>_log_<suffix>.txt` beside it.
   With `--archive-dir`, it also does the next two steps and writes `environment.yml` and `pip_freeze.txt`:
   ```bash
   python scripts/submit_job.py --archive-dir my_archive/ --settings <settings file> <date>_sbatch_<suffix>.sbatch
   ```
2. `scripts/archive_job.py` copies the files of one job into its archive folder.
   With `--move`, it moves them.
   If `log.txt` exists in the archive folder, the new JobIDs are added to it.
   The files of a replaced JobID move to `previous/<jobid>/`:
   ```bash
   python scripts/archive_job.py --input-dir mockup_example/ --archive-dir my_archive/ YYYY-MM-DD train
   ```
   Without `--input-dir`, the command uses `$WORK`. Without `--archive-dir`, it uses `$JOB_ARCHIVE`.
3. `scripts/write_metadata.py` creates or updates `metadata.json` in an archive folder:
   ```bash
   python scripts/write_metadata.py --repository-file mockup_example/repository_list.txt \
       --settings mockup_example/project_settings/mockup.json my_archive/YYYY-MM-DD_train/
   ```
   The settings file gives the HPC user and the repositories of its `repositories` entry.
   The repository file gives more repositories.
   Each line holds a name and a path, separated by whitespace, e.g. a tab.
   With `--settings` or `--repository-file`, the archive records the git hash of these repositories and of
   slurm-workflows, and the version of slurm-workflows. Without both, the recorded hashes and version stay.

## Older archives

An older archive can have keys in another format, e.g. `job-name` and `Reportseff`.
`scripts/summary.py` cannot read them.
Rename the keys once:

```bash
python scripts/migrate_metadata_keys.py --dry-run <archive_dir>   # list the files which change
python scripts/migrate_metadata_keys.py <archive_dir>
```

`scripts/migrate_metadata_keys.py` is temporary and will be removed after the migration of the
cluster archive.

### The processing keys of an older job

The deploy step of cochlea-net writes `cochlea`, `stains` and `models` since 2026-11.
`scripts/add_processing_metadata.py` adds them to an older job of cochlea-net:

```bash
python scripts/add_processing_metadata.py --dry-run <archive_dir>   # list the jobs which change
python scripts/add_processing_metadata.py [--settings <settings file>] [--pattern <text>] <archive_dir>
```

`cochlea` comes from the archive folder.
The command looks for a cochlea name in the `sbatch.sbatch` files of the folder, e.g. `G_EK_000233_L`,
whose short form is the last part of the folder name, e.g. `GEK233L`.
A folder name from before 2026-11-20 has no version suffix of the cochlea, e.g. `MAMDN163L` for
`M_AMD_N163_L_v2`, and an older folder name can keep the leading zeros, e.g. `MAMD000137L`.
Both forms match.
Every job of the folder gets it, also a backfilled job in `previous/<jobid>/` without `sbatch.sbatch`.

`stains` and `models` come from the prediction folders which `sbatch.sbatch` names, e.g.
`predictions/<cochlea>/IHC_v11b`.
A prediction folder without a stain prefix holds the default stain of its group.
A name with a shell variable, e.g. `IHC_v11-"$VERSION"`, gives no model, because the script does not
hold the full name.
A step without a prediction folder, e.g. `download_image`, gets the values of the other steps of its
pipeline run.
The command joins the steps of a run with `run` and `depends_on` of the `pipeline` entry.

A synapse folder, e.g. `synapse_v3_ihc_v11b`, holds only the version parts `v3` and `v11b`.
The IHC key comes from the IHC mask of `mask_synapses`, e.g. `IHC_v11b.ome.zarr`.
The synapse key is the one key of `models.Synapses` in the settings file with the version part, e.g.
`synapse_v3` for `v3`.
Without `--settings`, the command reads `project_settings/cochlea-net.json`.

- A job keeps an existing entry. A different result gives a warning.
- A run whose scripts name two versions or two stains of one model gets no `stains` and no `models`.
  The command prints a warning.
- A run whose version part matches no key, or more than one key, of the settings file gets no
  `stains` and no `models`. The command prints a warning.
- `--pattern` selects the jobs to update. The other jobs still give the values of their folders and runs.
- The command lists the jobs without a cochlea and the jobs without a model version, e.g. the jobs
  without a group, the jobs which were submitted by hand, and the backfilled jobs in `previous/<jobid>/`.
- A note lists the keys of the scripts which the settings file does not have.
