#!/usr/bin/python
# -- coding: utf-8 --
"""author: Martin Schilling (martin.schilling@med.uni-goettingen.de), 2025

Deployment of the jobs of the cochlea-net project: segmentation of SGNs and IHCs, detection of
ribbon synapses, and the export of the results to MoBIE and the S3 bucket.
"""
import json
import math
import os
import re
import shlex
import sys
from typing import Optional

from slurm_workflows.inputs import job_variables, path_exists, rclone_config_file, rclone_config_remotes
from slurm_workflows.pipelines import missing_templates
from slurm_workflows.projects.cochlea_net.mobie import DATASET_FILE, rclone, s3_datasets, source_image_path
from slurm_workflows.templates import TEMPLATE_SUFFIX, fill_placeholders, placeholders_in

# Written by the apply step. It is the input of the segmentation step.
SEGMENTATION_INPUT = "predictions.zarr"

# Written by the mask step. cochlea-net keeps an existing mask, even an incomplete one.
MASK = "mask.zarr"

# Scale level of an OME-Zarr transferred from the S3 bucket.
OME_ZARR_KEY = "s0"

# Input key of an n5, filled with the setup index. An n5 which holds every stain has one setup per
# stain. An n5 which holds one stain uses setup 0.
N5_KEY = "setup{}/timepoint0/s0"

REQUIRED_SETTINGS = ("data_dir", "models")

# Steps of a pipeline which export the result to MoBIE. They need a MoBIE project to write into.
MOBIE_STEPS_KEY = "mobie_steps"

# Steps at the end of a pipeline which check its result and remove the intermediate data. The steps
# of the second key remove a local MoBIE copy, so they need the MoBIE steps.
CLEANUP_STEPS_KEY = "cleanup_steps"
MOBIE_CLEANUP_STEPS_KEY = "mobie_cleanup_steps"

# Key of the group of a pipeline, and of a row of the steps file. A step without a group gets the
# group of the pipeline.
GROUP_KEY = "group"

# One row per template in its folder: the group of the step and its resources, with the deviations
# of a species under the species code, e.g. {"group": "SGN", "time": "00:25:00", "mem": "96G",
# "G": {"time": "01:30:00"}}. The default resources fit mice.
STEPS_FILE = "steps.json"

# Keys of a row of the steps file which become placeholders. A job parameter overrides them. Every
# row has 'time' and 'mem'. The row of an array template also has 'instances', the number of tasks
# of the job array, which gives the placeholder 'last_instance' for '#SBATCH -a 0-<last_instance>'.
RESOURCE_KEYS = ("time", "mem", "instances")
INSTANCES_KEY = "instances"

# Optional key of a row of the steps file: a rule which sets 'time' from the size of the input, e.g.
# {"input": "<data_dir>/<cochlea>/<raw_folder>", "mb_per_s": 100, "margin": 1.5, "round": "00:30:00",
# "min": "01:00:00", "max": "48:00:00"}. 'input' is a path with placeholders. A species entry can change
# single keys of the rule. A 'time' parameter wins over the rule, and the rule wins over the 'time' of
# the row. The 'time' of the row stays for an input which does not exist yet.
TIME_RULE_KEY = "time_from_size"
TIME_RULE_KEYS = ("input", "mb_per_s", "margin", "round", "min", "max")

# The segment step of a group needs the watershed parameters of its model, as the placeholders
# '<group>_<key>', e.g. 'sgn_center_distance_threshold'. A parameter of the same name overrides one.
WATERSHED_PLACEHOLDER = "center_distance_threshold"

# First step of a pipeline with '--download'. It copies the OME-Zarr of the stain from the S3 bucket.
DOWNLOAD_STEP = "download_image"

# Last step of a pipeline with '--cleanup-input'. It removes the image data of the stain.
CLEANUP_INPUT_STEP = "cleanup_input"

# Step which converts the raw tiles of the microscope to the n5 and XML of the stitching. The raw
# tiles hold every stain, so the step has no group and no stain.
CONVERSION_STEP = "convert_data"

# Folder of the raw tiles in the cochlea folder. UKON uses the same name.
RAW_FOLDER = "1_raw"

# Step which registers the tiles and the channels of the converted data with BigStitcher-Spark. The scripts are in
# the repository cochlea-stitching. The result is a BigStitcher project in the subfolder 'spark' of the converted
# data.
REGISTER_STEP = "register_stitching"

# Steps of the stitching. They read the tiles of every stain, so they take no group, no stain and no 'stains'. They
# name the converted data '<converted_name>'.
STITCHING_STEPS = (CONVERSION_STEP, REGISTER_STEP)

# Parameter of the object measures: the stains to measure, one job each, see `split_job()`. Default: the
# stain of the group.
MEASURE_STAINS_KEY = "measure_stains"

# The stain of one object measures job: the override of `split_job()`, a placeholder and an entry of
# metadata.json. A template with this placeholder gets one job per stain of `MEASURE_STAINS_KEY`, and the
# stain in its names.
MEASURE_STAIN_KEY = "measure_stain"

# Placeholder of the object measures: the start of the file names of the job, with '-' for '_', e.g.
# 'Otof_IHC-v11' for the table 'Otof_IHC-v11_object-measures-bg-mask.tsv'.
MEASURE_NAME_PLACEHOLDER = "measure_name"

# Parameter of the registration: the number of tile rows of the grid. The data does not give it.
GRID_ROWS_KEY = "grid_rows"

# Setting of the registration: the path of the release jar of BigStitcher-Spark.
SPARK_JAR_KEY = "bigstitcher_spark_jar"

# Entry of 'repositories' in the settings for the clone of cochlea-stitching. It gives the placeholder
# 'repo:cochlea-stitching', and the archive records its git hash.
STITCHING_REPOSITORY = "cochlea-stitching"

# cochlea-net loads this checkpoint from a model folder.
CHECKPOINT_FILE = "best.pt"

# The grid search of cochlea-net writes the watershed values of a checkpoint to
# '<checkpoint without extension>' + WATERSHED_PARAMETER_SUFFIX, e.g. 'best_best_params.json' for 'best.pt'.
WATERSHED_PARAMETER_SUFFIX = "_best_params.json"

# The segment step of these groups gives a note if a default replaces a watershed value of the model.
WATERSHED_NOTE_GROUPS = ("IHC",)

# Watershed defaults, used if the model has no parameter file, see `watershed_parameter_file()`.
WATERSHED_DEFAULTS = {
    # default for SGN_v2
    "SGN": {"center_distance_threshold": "0.4",
            "boundary_distance_threshold": "0.5",
            "distance_smoothing": "0"},
    # default for IHC_v4b
    "IHC": {"center_distance_threshold": "0.5",
            "boundary_distance_threshold": "0.6",
            "distance_smoothing": "0.6"},
}

# The mask step of a group uses these placeholders as '<group>_<key>', e.g. 'sgn_legacy_mask'. The
# default rule of cochlea-net (since 2026-11) has no threshold. The legacy rule uses the absolute
# threshold, or an adaptive one for "None".
MASK_PLACEHOLDER = "legacy_mask"
MASK_DEFAULTS = {"masking_threshold": "None", MASK_PLACEHOLDER: "false"}

# One entry per group of jobs. 'stain' is the default of the 'stain_<group>' parameter, 'version'
# names the parameter which selects the model, and 'models' is the group of the settings file.
GROUPS = {
    "SGN": {"stain": "PV", "version": "sgn_version", "models": "SGN"},
    "IHC": {"stain": "Vglut3", "version": "ihc_version", "models": "IHC"},
    "synapses": {"stain": "CTBP2", "version": "synapse_version", "models": "Synapses"},
}

# Model version which is used if 'synapse_version' is not a parameter of the job.
DEFAULT_SYNAPSE_VERSION = "synapse_v3"

# Detection threshold of the synapse jobs, per version part of the model key (see `version_part()`),
# so that 'synapse_v12' and 'synapses_v12' get the same value. A version without an entry gets the
# default of v3, which is also the default of `run_detection` in cochlea-net. v12 is the mean ensemble
# of cochlea-net #175, whose threshold was selected on the val crops. A parameter of the same name
# overrides the value.
SYNAPSE_THRESHOLD_PLACEHOLDER = "synapse_threshold"
SYNAPSE_THRESHOLDS = {"v12": "0.15"}
DEFAULT_SYNAPSE_THRESHOLD = "0.5"

# Model versions of a synapse job, which also name its jobs. The fields are the version parts of the
# model keys, e.g. 'v3' of 'synapse_v3'.
SYNAPSE_VERSIONS = "{synapse}_ihc_{ihc}"

# Name of the prediction folder and the MoBIE source of the synapse jobs, filled with `SYNAPSE_VERSIONS`.
# cochlea-net reads the source by this name.
SYNAPSE_SOURCE = "synapse_{versions}"

# The prediction folder of an SGN or IHC job is '[<stain>_]<key>', and the key is '<model group>_<version
# part>'. A synapse prediction folder has the format `SYNAPSE_SOURCE`. The patterns read the model
# versions back from an archived script. They assume that a stain and a version part hold only letters,
# digits and '-'. So a file name such as 'IHC_v11.json' is no prediction folder, and a name with a shell
# variable such as 'IHC_v11-"$VERSION' gives no truncated version.
NAME_PART = "[A-Za-z0-9-]+"
GROUP_MODELS = "|".join(spec["models"] for name, spec in GROUPS.items() if name != "synapses")
GROUP_PREDICTION = re.compile(rf"(?:({NAME_PART})_)?(({GROUP_MODELS})_{NAME_PART})")
SYNAPSE_PREDICTION = re.compile(rf"(?:({NAME_PART})_)?" + SYNAPSE_SOURCE.format(
    versions=SYNAPSE_VERSIONS.format(synapse=f"({NAME_PART})", ihc=f"(?:({NAME_PART})_)?({NAME_PART})")))


def add_arguments(
    parser,
) -> None:
    """Add the options of the project to the parser of `slurm_wf.deploy`.

    Args:
        parser: `argparse.ArgumentParser` of `slurm_wf.deploy`.
    """
    parser.add_argument("--no-mobie", dest="no_mobie", action="store_true",
                        help="Leave the MoBIE steps of a pipeline out, to process a cochlea without "
                             "exporting the result. Needs -p.")
    parser.add_argument("--no-cleanup", dest="no_cleanup", action="store_true",
                        help="Leave the cleanup steps of a pipeline out, to keep the intermediate data, "
                             "such as predictions.zarr. Needs -p.")
    parser.add_argument("--group", type=str, default=None,
                        help="Group of a template which serves more than one group, such as a MoBIE "
                             "export. It overrides the group of the pipeline. "
                             f"Available: {sorted(GROUPS)}")
    parser.add_argument("--download", action="store_true",
                        help="Add a first step which downloads the OME-Zarr of the stain from the S3 bucket "
                             "to <data_dir>/<cochlea>. The other steps read it. Needs -p and a group, from the "
                             "pipeline or --group.")
    parser.add_argument("--cleanup-input", dest="cleanup_input", action="store_true",
                        help="Add a last step which removes the image data of the stain, if the S3 bucket "
                             "holds its OME-Zarr. From an n5, only the setup of the stain is removed. "
                             "Needs -p and a group, from the pipeline or --group.")


def select_steps(
    definition: dict,
    settings: dict,
    args,
) -> list:
    """Return the steps of a pipeline to submit.

    The MoBIE steps need a project to write into. Without one they are dropped instead of failing,
    so a pipeline runs on an account which uses no MoBIE project. '--no-mobie' drops them for a
    single run, because the processing of a cochlea does not depend on the export.

    The cleanup steps come last, so that a failed step of the chain cancels them and its
    intermediate data stays for a rerun. A MoBIE cleanup step runs only with the MoBIE steps.
    '--no-cleanup' drops every cleanup step for a single run.

    '--download' adds the download step at the start. It needs a group, because it downloads the
    stain of one group. '--cleanup-input' adds the step which removes that image data at the end.
    It also needs a group, and '--no-cleanup' does not drop it.

    Args:
        definition: Output of `load_pipeline()`.
        settings: Output of `load_settings()`.
        args: Parsed command line options.

    Returns:
        list: The steps to submit, in order.
    """
    for key in (MOBIE_STEPS_KEY, CLEANUP_STEPS_KEY, MOBIE_CLEANUP_STEPS_KEY):
        if not isinstance(definition.get(key, []), list):
            raise ValueError(f"Pipeline {definition['name']} needs a list of steps for '{key}'.")

        missing = missing_templates(definition["template_dir"], definition.get(key, []))
        if missing:
            raise ValueError(f"Pipeline {definition['name']} refers to steps without a template: {missing}.")

    for option, given in (("--download", args.download), ("--cleanup-input", args.cleanup_input)):
        if given and definition.get(GROUP_KEY) is None and args.group is None:
            raise ValueError(f"{option} needs a group. Pipeline {definition['name']} has none, "
                             "so it reads every stain from an n5.")

    steps = list(definition["steps"])
    if args.download:
        steps.insert(0, DOWNLOAD_STEP)

    mobie_steps = definition.get(MOBIE_STEPS_KEY, [])
    cleanup_steps = list(definition.get(CLEANUP_STEPS_KEY, []))
    mobie_cleanup_steps = definition.get(MOBIE_CLEANUP_STEPS_KEY, [])

    if settings.get("mobie_project") and not args.no_mobie:
        steps += mobie_steps
        cleanup_steps += mobie_cleanup_steps
    elif mobie_steps or mobie_cleanup_steps:
        reason = ("--no-mobie was given" if args.no_mobie
                  else "the settings file names no 'mobie_project'")
        print(f"The MoBIE steps are skipped, because {reason}: " +
              ", ".join(mobie_steps + mobie_cleanup_steps) + ".")

    if args.no_cleanup:
        if cleanup_steps:
            print("The cleanup steps are skipped, because --no-cleanup was given: " + ", ".join(cleanup_steps) + ".")
        cleanup_steps = []

    if args.cleanup_input:
        cleanup_steps.append(CLEANUP_INPUT_STEP)

    return steps + cleanup_steps


def watershed_parameter_file(
    model_path: str,
) -> str:
    """Return the path of the watershed parameter file of a trained model.

    The name is the one of the grid search of cochlea-net: the checkpoint without its extension, with
    `WATERSHED_PARAMETER_SUFFIX`. The checkpoint of a model folder is `CHECKPOINT_FILE`.

    Args:
        model_path: Path of the trained model, a checkpoint folder or a model file.

    Returns:
        str: '<folder>/best_best_params.json' for a model folder, '<name>_best_params.json' next to a model file
            '<name>.pt'.
    """
    checkpoint = os.path.join(model_path, CHECKPOINT_FILE) if os.path.isdir(model_path) else model_path
    return os.path.splitext(checkpoint)[0] + WATERSHED_PARAMETER_SUFFIX


def watershed_parameters(
    model_path: str,
) -> Optional[dict]:
    """Read the watershed parameters of a trained model.

    Args:
        model_path: Path of the trained model, a checkpoint folder or a model file.

    Returns:
        dict: Watershed parameters of the file of `watershed_parameter_file()`, or None if the file does not exist.

    Raises:
        ValueError: If the file does not exist, but a file with a similar name does, e.g. 'best_best_params.txt'
            in the model folder. The defaults of the group would silently replace the values of the model.
    """
    parameter_file = watershed_parameter_file(model_path)

    if not os.path.exists(parameter_file):
        # A similar file has another extension, e.g. 'best_best_params.txt', or comes from the grid search of
        # cochlea-net with the folder as the model. The grid search removes an extension of the model path, so it
        # writes '<folder>_best_params.json' next to the folder, 'v12_best_params.json' for a folder 'v12.1', and
        # '<folder>/_best_params.json' for a path which ends in '/'.
        stem = os.path.splitext(WATERSHED_PARAMETER_SUFFIX)[0]
        prefixes = [os.path.splitext(parameter_file)[0]]
        if os.path.isdir(model_path):
            prefixes += [os.path.splitext(os.path.normpath(model_path))[0] + stem, os.path.join(model_path, stem)]
        similar_files = []
        for prefix in prefixes:
            folder, start = os.path.split(prefix)
            if os.path.isdir(folder):
                similar_files += [os.path.join(folder, name) for name in sorted(os.listdir(folder))
                                  if name.startswith(start)]
        if similar_files:
            raise ValueError(f"The watershed parameter file {parameter_file} does not exist, but similar files do: "
                             f"{', '.join(similar_files)}. Save the watershed values of the model as "
                             f"{parameter_file}.")
        return None

    with open(parameter_file, "r") as myfile:
        parameters = json.load(myfile)["params"]

    return {key: str(parameters[key]) for key in
            ("center_distance_threshold", "boundary_distance_threshold", "distance_smoothing")}


def mask_parameters(
    placeholder_values: dict,
    prefix: str,
) -> dict:
    """Return the mask parameters of a group, with the defaults of `MASK_DEFAULTS`.

    cochlea-net rejects a threshold without the legacy rule only when the mask job runs. This check
    stops the deployment before a job is queued.

    Args:
        placeholder_values: Settings and parameters of the job.
        prefix: Group in lower case, e.g. 'ihc'.

    Returns:
        dict: The placeholders `<prefix>_masking_threshold` and `<prefix>_legacy_mask`. The flag is
            'true' or 'false', because the template compares it with 'true'.
    """
    threshold_key = f"{prefix}_masking_threshold"
    legacy_key = f"{prefix}_{MASK_PLACEHOLDER}"
    threshold = str(placeholder_values.get(threshold_key, MASK_DEFAULTS["masking_threshold"]))
    legacy = str(placeholder_values.get(legacy_key, MASK_DEFAULTS[MASK_PLACEHOLDER])).lower()

    if legacy not in ("true", "false"):
        raise ValueError(f"'{legacy_key}' must be true or false, not '{legacy}'.")
    if legacy == "false" and threshold != "None":
        raise ValueError(f"'{threshold_key}' {threshold} applies only to the legacy rule of the mask. "
                         f"Remove it, or set '{legacy_key}' to true.")

    return {threshold_key: threshold, legacy_key: legacy}


def synapse_threshold(
    placeholder_values: dict,
) -> str:
    """Return the detection threshold of a synapse job, with the default of its model version.

    The detection runs after the prediction array, so this check stops an invalid value before the
    chain is queued.

    Args:
        placeholder_values: Settings and parameters of the job, with 'synapse_version'.

    Returns:
        str: The parameter `SYNAPSE_THRESHOLD_PLACEHOLDER`, else the value of `SYNAPSE_THRESHOLDS`
            for the version, else `DEFAULT_SYNAPSE_THRESHOLD`.
    """
    default = SYNAPSE_THRESHOLDS.get(version_part(placeholder_values["synapse_version"]), DEFAULT_SYNAPSE_THRESHOLD)
    threshold = str(placeholder_values.get(SYNAPSE_THRESHOLD_PLACEHOLDER, default))

    try:
        valid = 0 < float(threshold) < 1
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"'{SYNAPSE_THRESHOLD_PLACEHOLDER}' must be a number between 0 and 1, not '{threshold}'.")

    return threshold


def step_row(
    template_file: str,
    species: str,
) -> tuple:
    """Return the group, the resources and the time rule of a template from the steps file in its folder.

    The file has one row per template, so a renamed or a new template without a row fails here
    instead of being treated as another step.

    Args:
        template_file: Path of the template.
        species: Species code of the cochlea, e.g. `G`.

    Returns:
        tuple of:
            str  - the key of `GROUPS`, or None for a template which serves every group, such as a MoBIE step
            dict - the values of `RESOURCE_KEYS`, with the deviations of the species applied
            dict - the `TIME_RULE_KEY` rule with the deviations of the species applied, or None
    """
    steps_file = os.path.join(os.path.dirname(template_file), STEPS_FILE)
    step = os.path.basename(template_file)[:-len(TEMPLATE_SUFFIX)]

    if not os.path.isfile(steps_file):
        raise FileNotFoundError(f"The steps file {steps_file} of the template {template_file} does not exist.")
    with open(steps_file, "r") as myfile:
        steps = json.load(myfile)

    if step not in steps:
        raise ValueError(f"The template {template_file} has no row in {steps_file}. Add its group and resources.")

    row = steps[step]
    group = row.get(GROUP_KEY)
    if group is not None and group not in GROUPS:
        raise ValueError(f"Unknown group '{group}' of {step} in {steps_file}. Available groups: {sorted(GROUPS)}.")

    species_row = row.get(species, {})
    resources = {key: row[key] for key in RESOURCE_KEYS if key in row}
    resources.update({key: species_row[key] for key in RESOURCE_KEYS if key in species_row})

    time_rule = None
    if TIME_RULE_KEY in row:
        time_rule = {**row[TIME_RULE_KEY], **species_row.get(TIME_RULE_KEY, {})}
        missing = [key for key in TIME_RULE_KEYS if key not in time_rule]
        unknown = sorted(set(time_rule) - set(TIME_RULE_KEYS))
        if missing or unknown:
            raise ValueError(f"The '{TIME_RULE_KEY}' of {step} in {steps_file} needs exactly the keys "
                             f"{list(TIME_RULE_KEYS)}. Missing: {missing}. Unknown: {unknown}.")
    elif TIME_RULE_KEY in species_row:
        raise ValueError(f"The species '{species}' of {step} in {steps_file} changes '{TIME_RULE_KEY}', but the row "
                         "has no such rule.")

    return group, resources, time_rule


def cochlea_parts(
    cochlea: str,
) -> tuple:
    """Split the name of a cochlea, e.g. 'M_AMD_000137_L', 'M_AMD_000137_L_v2' or 'M_LR_000169_R_fused'.

    The suffix marks a second acquisition, e.g. '_v2', or another S3 dataset of the same cochlea,
    e.g. '_fused'.

    Args:
        cochlea: Name of the cochlea.

    Returns:
        tuple of str: the species, the experimenter initials, the animal index, the side, and the
            suffix with its '_', e.g. '_v2', or an empty string.

    Raises:
        ValueError: If the name does not have the format of a cochlea.
    """
    content = cochlea.split("_")
    if (len(content) not in (4, 5) or not all(content) or
            (len(content) == 5 and re.fullmatch("[A-Za-z0-9]+", content[4]) is None)):
        raise ValueError(f"The parameter cochlea '{cochlea}' does not have the format "
                         "<species>_<initials>_<index>_<side>[_<suffix>], e.g. M_AMD_000137_L or M_AMD_000137_L_v2.")
    suffix = "_" + content[4] if len(content) == 5 else ""
    return content[0], content[1], content[2], content[3], suffix


def short_cochlea_name(
    cochlea: str,
) -> str:
    """Return the cochlea part of the names of a job, e.g. 'MAMD137L', 'MAMD137Lv2' or 'MLR169Rfused'.

    The suffix stays, so two datasets of a cochlea do not share an archive folder.

    Args:
        cochlea: Name of the cochlea.

    Returns:
        str: The name without '_' and without the leading zeros of the animal index.
    """
    species, experimenter, number, side, suffix = cochlea_parts(cochlea)
    return f"{species}{experimenter}{number.lstrip('0')}{side}{suffix[1:]}"


def n5_name(
    prefix: str,
    number: str,
    side: str,
    stains: list,
    suffix: str,
) -> str:
    """Return the file name of the n5 written by the initial processing.

    Args:
        prefix: Species and experimenter initials.
        number: Animal index of the cochlea, with leading zeros.
        side: Side of the cochlea.
        stains: Every stain of the n5, in the order of its setups.
        suffix: Suffix of the cochlea name, e.g. '_v2', or an empty string.

    Returns:
        str: File name of the n5.
    """
    stains_str = "_".join(stains)

    return f"{prefix}_{number.lstrip('0')}{side}_{stains_str}_fused{suffix}.n5"


def prediction_name(
    group: str,
    stain: str,
    version: str,
) -> str:
    """Return the name of the prediction folder of one group.

    The stain is part of the name if it deviates from the default of the group. A prediction of a
    different stain must not overwrite the prediction of the default stain.

    Args:
        group: Key of `GROUPS`.
        stain: Stain of the job.
        version: Model version of the job.

    Returns:
        str: Name of the prediction folder.
    """
    if stain == GROUPS[group]["stain"]:
        return version

    return f"{stain}_{version}"


def job_stain(
    group: str,
    stain: str,
) -> str:
    """Return the stain which enters the names of a job, or an empty string for the default stain.

    The sbatch script, its archive folder and the Slurm job name carry a stain which is not the
    default of the group. So two runs of one step on two stains of a cochlea never share an archive
    folder.

    Args:
        group: Key of `GROUPS`, or None for a job without a group.
        stain: Stain of the job. A job without a group ignores it.

    Returns:
        str: The stain, or an empty string.
    """
    if group is None or stain == GROUPS[group]["stain"]:
        return ""
    return stain


def version_part(
    version: str,
) -> str:
    """Return the version part of a model key in lowercase, e.g. 'v11' of 'IHC_v11'.

    Args:
        version: Model key of the settings file.

    Returns:
        str: The text after the first '_', or the full key if it has no '_'.
    """
    return version.split("_", 1)[-1].lower()


def synapse_versions(
    synapse_version: str,
    stain_ihc: str,
    ihc_version: str,
) -> str:
    """Return the model versions of a synapse job in the format `SYNAPSE_VERSIONS`, e.g. 'v3_ihc_v11'.

    The spelling of the model keys does not change the result. A non-default IHC stain is part of the
    IHC field, e.g. 'v3_ihc_myo7a_v11'.

    Args:
        synapse_version: Model key of the synapse detection.
        stain_ihc: Stain of the IHC segmentation.
        ihc_version: Model key of the IHC segmentation.

    Returns:
        str: The version parts of both models.
    """
    return SYNAPSE_VERSIONS.format(
        synapse=version_part(synapse_version),
        ihc=prediction_name("IHC", stain_ihc, version_part(ihc_version)).lower())


def synapse_ihc_prediction_name(
    stain_synapses: str,
    synapse_version: str,
    stain_ihc: str,
    ihc_version: str,
) -> str:
    """Return the name of the prediction folder of the synapse jobs.

    The prediction runs on the dilated IHC segmentation and the detections are matched to it, so the
    result depends on two model versions. The joined name keeps a run against another IHC
    segmentation from overwriting an earlier one.

    The name is also the MoBIE source of the detections, which cochlea-net reads by name.
    `SYNAPSE_SOURCE` sets the format, e.g. 'synapse_v3_ihc_myo7a_v11', see `synapse_versions()`.
    A non-default synapse stain is a prefix of the name.

    Args:
        stain_synapses: Stain of the synapse jobs.
        synapse_version: Model key of the synapse detection.
        stain_ihc: Stain of the IHC segmentation.
        ihc_version: Model key of the IHC segmentation.

    Returns:
        str: Name of the prediction folder.
    """
    name = SYNAPSE_SOURCE.format(versions=synapse_versions(synapse_version, stain_ihc, ihc_version))
    return prediction_name("synapses", stain_synapses, name)


def job_version(
    group: str,
    placeholder_values: dict,
) -> str:
    """Return the model version which enters the names of a job, e.g. 'v11' or 'v3_ihc_v11'.

    The names carry the version part of the model key, not the full key, to keep them short. Two
    runs of one step with two model versions of a cochlea therefore never share an archive folder.

    Args:
        group: Key of `GROUPS`, or None for a job without a group.
        placeholder_values: Placeholder values of the job, with the version parameter of the group.

    Returns:
        str: The version part of the group, the versions of `synapse_versions()` for the synapse
            jobs, or an empty string for a job without a group.
    """
    if group is None:
        return ""
    if group == "synapses":
        return synapse_versions(placeholder_values["synapse_version"], placeholder_values["stain_IHC"],
                                placeholder_values["ihc_version"])
    return version_part(placeholder_values[GROUPS[group]["version"]])


def job_models(
    group: str,
    placeholder_values: dict,
) -> dict:
    """Return the model keys of a job, for the key 'models' of its metadata.json.

    The values are the full keys of the settings file, because a later model can have a key without a
    version part. The synapse jobs also depend on the IHC segmentation.

    Args:
        group: Key of `GROUPS`, or None for a job without a group.
        placeholder_values: Placeholder values of the job, with the version parameter of the group.

    Returns:
        dict: The model key of each model group of the settings file, e.g. {"IHC": "IHC_v11b"}, or an
            empty dictionary for a job without a group.
    """
    return {GROUPS[name]["models"]: placeholder_values[GROUPS[name]["version"]] for name in job_groups(group)}


def job_stains(
    group: str,
    placeholder_values: dict,
) -> dict:
    """Return the stains of a job, for the key 'stains' of its metadata.json.

    The names of a job hold only a stain which is not the default, so the metadata names every stain.
    The keys are the same as of `job_models()`.

    Args:
        group: Key of `GROUPS`, or None for a job without a group.
        placeholder_values: Placeholder values of the job, with the stain parameters of the groups.

    Returns:
        dict: The stain of each model group of the settings file, e.g. {"IHC": "Vglut3"}, or an empty
            dictionary for a job without a group.
    """
    return {GROUPS[name]["models"]: placeholder_values[f"stain_{name}"] for name in job_groups(group)}


def job_groups(
    group: str,
) -> list:
    """Return the groups whose model a job uses: its own group, and the IHC group for a synapse job.

    Args:
        group: Key of `GROUPS`, or None for a job without a group.

    Returns:
        list: Keys of `GROUPS`.
    """
    if group is None:
        return []
    return [group, "IHC"] if group == "synapses" else [group]


def parse_prediction_name(
    name: str,
) -> dict:
    """Read the model versions and the stains from the name of a prediction folder or a MoBIE source.

    This is the inverse of `prediction_name()` and `synapse_ihc_prediction_name()`. An SGN or IHC
    name holds the full model key. A synapse name holds only the version parts of both models, and the
    IHC stain in lower case.

    Args:
        name: Name of the prediction folder, e.g. 'Myo7a_IHC_v11b' or 'synapse_v3_ihc_v11b'.

    Returns:
        dict: Per model group of the settings file, the dictionary {"part", "key", "stain"}. 'key' is
            None if the name does not hold it. 'stain' is None for the default stain of the group. An
            empty dictionary if the name is not a prediction folder.
    """
    match = SYNAPSE_PREDICTION.fullmatch(name)
    if match is not None:
        return {GROUPS["synapses"]["models"]: {"part": match.group(2), "key": None, "stain": match.group(1)},
                GROUPS["IHC"]["models"]: {"part": match.group(4), "key": None, "stain": match.group(3)}}

    match = GROUP_PREDICTION.fullmatch(name)
    if match is not None:
        key = match.group(2)
        return {match.group(3): {"part": version_part(key), "key": key, "stain": match.group(1)}}

    return {}


def n5_candidates(
    prefix: str,
    number: str,
    side: str,
    stains: list,
    stain: str,
    suffix: str,
) -> list:
    """Return the n5 files which can hold one stain, with the input key of the stain.

    The initial processing writes one n5 which holds every stain. A cochlea which is transferred
    stain by stain has one n5 per stain instead, for example 'GLR_301L_PV_fused.n5'.

    Args:
        prefix: Species and experimenter initials.
        number: Animal index of the cochlea, with leading zeros.
        side: Side of the cochlea.
        stains: Every stain of the cochlea, in the order of the setups of the n5, or None.
        stain: The stain to read.
        suffix: Suffix of the cochlea name, e.g. '_v2', or an empty string.

    Returns:
        list of tuple: the file name and the input key of each candidate. The n5 with every stain
            comes first, if 'stains' holds the stain.
    """
    candidates = []

    if stains and stain in stains:
        candidates.append((n5_name(prefix, number, side, stains, suffix), N5_KEY.format(stains.index(stain))))

    candidates.append((n5_name(prefix, number, side, [stain], suffix), N5_KEY.format(0)))

    return candidates


def resolve_input(
    cochlea_dir: str,
    candidates: list,
) -> tuple:
    """Return the file name of the job input and the matching input key.

    The first candidate whose input key exists wins. The file alone is not enough, because
    'cleanup_input' removes only the setup of one stain from an n5. If no candidate exists, the
    first one is reported, so that `check_job_input()` or `check_steps()` names the preferred path.

    Args:
        cochlea_dir: Directory of the cochlea.
        candidates: File name and input key of each candidate, in the order of preference.

    Returns:
        tuple of str: the file name of the input, and its input key.
    """
    for name, key in candidates:
        if path_exists(os.path.join(cochlea_dir, name, key)):
            return name, key

    return candidates[0]


def s3_image_note(
    s3_remote: str,
    cochlea: str,
    stain: str,
) -> str:
    """Return whether the S3 bucket holds the image data of a stain which is missing locally.

    The stain is the name of a source in the `dataset.json` of the bucket. If the source lists image
    data, the note gives the command with '--download'. The note never stops the deployment, so a
    failed check becomes the note and is not raised.

    Args:
        s3_remote: rclone remote and bucket, in the form 'remote:bucket', or None.
        cochlea: Name of the cochlea, which is the dataset in the bucket.
        stain: The stain to read.

    Returns:
        str: The note, without the 'Note: ' prefix.
    """
    if s3_remote is None:
        return f"the settings file names no 's3_remote', so the S3 bucket was not checked for the source {stain}."

    # rclone gives the same error for a missing dataset folder and for a failed listing, so the
    # dataset list comes first. The transfer lists a source only after its data is complete, so a
    # data folder alone can be a partial copy.
    image = None
    try:
        if cochlea in s3_datasets(s3_remote):
            sources = json.loads(rclone(["cat", f"{s3_remote}/{cochlea}/{DATASET_FILE}"]))["sources"]
            if stain in sources:
                image = source_image_path(sources[stain], cochlea)
    except ValueError as exc:
        return f"the S3 bucket was not checked: {exc}"

    if image is None:
        return (f"the {DATASET_FILE} of {cochlea} in the S3 bucket lists no image data of a source {stain}, so "
                "the bucket holds no complete copy of the stain either.")

    command = " ".join(shlex.quote(arg) for arg in ["python"] + sys.argv + ["--download"])
    return (f"the S3 bucket holds {s3_remote}/{cochlea}/{image}. To download it in a first step "
            f"of the chain, run:\n    {command}")


def model_path(
    settings: dict,
    group: str,
    version: str,
) -> str:
    """Look up the path of a trained model in the settings.

    Args:
        settings: Output of `load_settings()`.
        group: Model group, one of the keys of the 'models' entry.
        version: Model version within the group.

    Returns:
        str: Path of the trained model.
    """
    models = settings["models"].get(group, {})
    if version not in models:
        raise ValueError(f"Add missing model path. No match for {group} model: {version}. "
                         f"Available versions: {sorted(models)}.")
    return models[version]


def path_size(
    path: str,
) -> Optional[int]:
    """Return the size of a file, or of all files below a folder, in bytes.

    Args:
        path: Path of a file or a folder.

    Returns:
        int: The size in bytes, or None if the path does not exist.
    """
    if os.path.isfile(path):
        return os.path.getsize(path)
    if not os.path.isdir(path):
        return None
    return sum(os.path.getsize(os.path.join(root, name)) for root, _, names in os.walk(path) for name in names)


def slurm_seconds(
    value: str,
) -> int:
    """Return the seconds of a Slurm time in the format HH:MM:SS, e.g. '48:00:00'.

    Args:
        value: Time with hours, minutes and seconds. The hours can exceed 23.

    Returns:
        int: The time in seconds.
    """
    match = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d)", str(value))
    if match is None:
        raise ValueError(f"The time '{value}' does not have the format HH:MM:SS.")
    hours, minutes, seconds = (int(part) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def slurm_time(
    seconds: int,
) -> str:
    """Return a number of seconds as a Slurm time in the format HH:MM:SS. The hours can exceed 23."""
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def time_from_size(
    n_bytes: int,
    rule: dict,
) -> str:
    """Return the time limit of a job for an input of this size, from a `TIME_RULE_KEY` rule.

    The limit is the time at 'mb_per_s' times 'margin', rounded up to a multiple of 'round', and
    between 'min' and 'max'.

    Args:
        n_bytes: Size of the input in bytes.
        rule: The rule of the steps file, with the keys `TIME_RULE_KEYS`.

    Returns:
        str: The time limit in the format HH:MM:SS.
    """
    rate = float(rule["mb_per_s"]) * 1e6
    margin = float(rule["margin"])
    step = slurm_seconds(rule["round"])
    if rate <= 0 or margin <= 0 or step <= 0:
        raise ValueError(f"'mb_per_s', 'margin' and 'round' of '{TIME_RULE_KEY}' must be positive: {rule}.")
    seconds = math.ceil(n_bytes / rate * margin / step) * step
    seconds = min(max(seconds, slurm_seconds(rule["min"])), slurm_seconds(rule["max"]))
    return slurm_time(seconds)


def apply_time_rule(
    placeholder_values: dict,
    rule: dict,
    step_name: str,
) -> str:
    """Set 'time' from the size of the input of a `TIME_RULE_KEY` rule, if the input exists.

    Args:
        placeholder_values: The placeholder values of the job, with 'time' of the steps file. The dictionary is
            changed in place.
        rule: The rule of the steps file, with the keys `TIME_RULE_KEYS`.
        step_name: Name of the step, for the note.

    Returns:
        str: A note which gives the time limit and its source.
    """
    lines, missing = fill_placeholders([rule["input"]], placeholder_values)
    if missing:
        raise ValueError(f"The 'input' of '{TIME_RULE_KEY}' of {step_name} has placeholders without a value: "
                         f"{sorted(missing)}.")
    input_path = lines[0]
    n_bytes = path_size(input_path)
    if n_bytes is None:
        return (f"{step_name}: time limit {placeholder_values['time']} of {STEPS_FILE}, because {input_path} "
                "does not exist.")
    placeholder_values["time"] = time_from_size(n_bytes, rule)
    return (f"{step_name}: time limit {placeholder_values['time']} for {n_bytes / 1e9:.0f} GB in {input_path}, at "
            f"{rule['mb_per_s']} MB/s with a margin of {rule['margin']}. Set 'time' in the parameter file to "
            "override it.")


def check_register_values(
    placeholder_values: dict,
) -> int:
    """Check the values which the template `REGISTER_STEP` needs.

    Args:
        placeholder_values: The settings and the job parameters as placeholder values.

    Returns:
        int: The number of tile rows of the grid.
    """
    rows = placeholder_values.get(GRID_ROWS_KEY)
    if rows is None:
        raise ValueError(f"The registration needs the parameter '{GRID_ROWS_KEY}': the number of tile rows of the "
                         "grid, e.g. 2 for 3 columns x 2 rows of tiles, or 3 for 2 columns x 3 rows.")
    if isinstance(rows, bool) or not str(rows).isdigit() or int(rows) < 1:
        raise ValueError(f"The parameter '{GRID_ROWS_KEY}' must be a positive integer, not '{rows}'.")
    if not placeholder_values.get(SPARK_JAR_KEY):
        raise ValueError(f"The registration needs the key '{SPARK_JAR_KEY}' in the settings file: the path of the "
                         "release jar of BigStitcher-Spark. See doc/hpc_04_data_conversion.md.")
    if f"repo:{STITCHING_REPOSITORY}" not in placeholder_values:
        raise ValueError(f"The registration needs the entry '{STITCHING_REPOSITORY}' in 'repositories' of the "
                         "settings file: the path of the clone of cochlea-stitching. See "
                         "doc/hpc_04_data_conversion.md.")
    return int(rows)


def split_job(
    parameters: dict,
    template_file: str,
    args,
) -> list:
    """Return one job for each stain of 'measure_stains' if the template has the placeholder 'measure_stain'.

    The stains of the object measures share no data: each stain computes its own background mask and
    reads the segmentation again. So separate jobs cost the same core-hours, but each job waits and
    runs for one stain only, and gets its own archive folder.

    Args:
        parameters: The parameters of the job.
        template_file: Path of the template.
        args: Parsed command line options.

    Returns:
        list: `{"measure_stain": <stain>}` for each stain of 'measure_stains'. `[{}]` for another template,
            or without 'measure_stains', so that a parameter file with the key also serves other jobs.
    """
    if MEASURE_STAINS_KEY not in parameters:
        return [{}]
    with open(template_file, "r") as myfile:
        if MEASURE_STAIN_KEY not in placeholders_in(myfile.read()):
            return [{}]

    stains = parameters[MEASURE_STAINS_KEY]
    # A stain enters file names and paths of the job.
    valid = (isinstance(stains, list) and stains and
             all(isinstance(stain, str) and re.fullmatch(r"[\w.-]+", stain) for stain in stains) and
             len(set(stains)) == len(stains))
    if not valid:
        raise ValueError(f"The parameter '{MEASURE_STAINS_KEY}' must be a list of different stain names, e.g. "
                         f"[\"Vglut3\", \"Otof\"], not {stains!r}.")
    return [{MEASURE_STAIN_KEY: stain} for stain in stains]


def prepare_step(
    settings: dict,
    placeholder_values: dict,
    template_file: str,
    args,
    definition: dict = None,
) -> tuple:
    """Add the placeholder values of one job, and name its sbatch script.

    The added placeholders, and which of them a parameter overrides, are listed in
    `doc/hpc_03_processing_pipelines.md`, section "Placeholders of the deployment".

    Args:
        settings: Output of `load_settings()`.
        placeholder_values: The settings and the job parameters as placeholder values. The dictionary is
            changed in place.
        template_file: Path of the template. Its row of the steps file gives the group and the
            resources. A template without a group gets the group of the pipeline or of '--group',
            except the `STITCHING_STEPS`, which take no group.
        args: Parsed command line options.
        definition: Output of `load_pipeline()`, or None for a single job.

    Returns:
        tuple of:
            dict - the placeholder values
            str  - the name of the sbatch script, without the date and the extension
            list - notes, which deploy prints after the warnings
            dict - entries of metadata.json: 'cochlea', for a job with a group 'stains' with
                   `job_stains()` and 'models' with `job_models()`, and for the object measures
                   'measure_stain'
    """
    notes = []

    if definition is None:
        given = [option for option, dest in (("--no-mobie", "no_mobie"), ("--no-cleanup", "no_cleanup"),
                                             ("--download", "download"), ("--cleanup-input", "cleanup_input"))
                 if getattr(args, dest)]
        if given:
            raise ValueError(f"Use {', '.join(given)} together with -p. A single job of -i has no steps "
                             "to add or drop.")

    missing = [key for key in REQUIRED_SETTINGS if key not in settings]
    if missing:
        raise ValueError(f"The settings file is missing the keys: {missing}.")

    # A template which serves more than one group, such as a MoBIE export, has no group in its
    # name. The pipeline or '--group' supplies it.
    pipeline_group = args.group
    if pipeline_group is None and definition is not None:
        pipeline_group = definition.get(GROUP_KEY)
    if pipeline_group is not None and pipeline_group not in GROUPS:
        raise ValueError(f"Unknown group '{pipeline_group}'. Available groups: {sorted(GROUPS)}.")

    # The stain of every group is known to a template of any group, because a job can read the
    # result of another group. The mask of the synapse jobs is the IHC segmentation.
    for group_name, group_spec in GROUPS.items():
        placeholder_values.setdefault(f"stain_{group_name}", group_spec["stain"])

    cochlea = placeholder_values["cochlea"]
    species, experimenter, number, side, suffix = cochlea_parts(cochlea)
    stains = placeholder_values.get("stains")

    prefix = "".join([species, experimenter])
    template_name = os.path.basename(template_file)
    step_name = template_name.split(".template")[0]

    step_group, resources, time_rule = step_row(template_file, species)
    time_given = "time" in placeholder_values
    for key, value in resources.items():
        placeholder_values.setdefault(key, value)
    if INSTANCES_KEY in placeholder_values:
        instances = str(placeholder_values[INSTANCES_KEY])
        if not instances.isdigit() or int(instances) < 1:
            raise ValueError(f"The number of array tasks '{INSTANCES_KEY}' must be a positive integer, "
                             f"not '{instances}'.")
        placeholder_values["last_instance"] = int(instances) - 1

    cochlea_dir = os.path.join(placeholder_values["data_dir"], cochlea)
    group = step_group
    if group is None:
        group = pipeline_group

    if step_name in STITCHING_STEPS:
        if pipeline_group is not None:
            raise ValueError(f"The template {template_name} reads the tiles of every stain, so it takes no group.")
        placeholder_values.setdefault("converted_name", cochlea)
        if step_name == CONVERSION_STEP:
            placeholder_values.setdefault("raw_folder", RAW_FOLDER)
        elif step_name == REGISTER_STEP:
            placeholder_values[GRID_ROWS_KEY] = check_register_values(placeholder_values)

    elif group is None:
        # The MoBIE templates convert every stain from an n5. The OME-Zarr of the S3 bucket is
        # their result, so it is no candidate.
        if not stains:
            raise ValueError(f"The template {template_name} needs the 'stains' parameter, which lists every "
                             "stain of the n5 data.")
        inputs = [resolve_input(cochlea_dir, n5_candidates(prefix, number, side, stains, stain, suffix))
                  for stain in stains]
        # The lists become bash arrays, so they are separated by spaces. A file name contains '_'.
        placeholder_values["cochlea_data"] = inputs[0][0]
        placeholder_values["cochlea_data_multi"] = " ".join(name for name, _ in inputs)
        placeholder_values["input_key_multi"] = " ".join(key for _, key in inputs)
        placeholder_values["channel_multi"] = " ".join(stains)

    else:
        group_spec = GROUPS[group]
        stain = placeholder_values[f"stain_{group}"]
        placeholder_values["stain"] = stain

        # The OME-Zarr of the S3 bucket is the fallback, because the n5 is deleted after a cochlea
        # is processed. The download step writes it only when the chain runs, so with '--download'
        # it is the only candidate.
        candidates = n5_candidates(prefix, number, side, stains, stain, suffix)
        candidates.append((f"{stain}.ome.zarr", OME_ZARR_KEY))
        if args.download:
            candidates = candidates[-1:]
        placeholder_values["cochlea_data"], placeholder_values["input_key"] = resolve_input(cochlea_dir, candidates)

        # The first step of a pipeline reads the image data and is rendered once per chain.
        if (definition is not None and not args.download and
                step_name == definition["steps"][0] and
                not path_exists(os.path.join(cochlea_dir, placeholder_values["cochlea_data"],
                                             placeholder_values["input_key"]))):
            notes.append(s3_image_note(placeholder_values.get("s3_remote"), cochlea, stain))

        if group == "synapses":
            placeholder_values.setdefault(group_spec["version"], DEFAULT_SYNAPSE_VERSION)

        if group_spec["version"] not in placeholder_values:
            raise ValueError(f"The template {template_name} needs the '{group_spec['version']}' parameter.")

        placeholder_values["model"] = model_path(settings, group_spec["models"],
                                                 placeholder_values[group_spec["version"]])

    # The prediction folder of every group whose model version is known, so that a template can
    # name the result of another group.
    for group_name, group_spec in GROUPS.items():
        model_version = placeholder_values.get(group_spec["version"])
        if model_version is not None:
            placeholder_values[f"{group_name.lower()}_prediction"] = prediction_name(
                group_name, placeholder_values[f"stain_{group_name}"], model_version)

    if group is not None:
        placeholder_values["prediction_dir"] = placeholder_values[f"{group.lower()}_prediction"]

    # The folder of the synapse jobs depends on two model versions. It is derived for every template,
    # so that a later step, such as the MoBIE export, can name their result.
    if "synapse_version" in placeholder_values and "ihc_version" in placeholder_values:
        placeholder_values["synapse_ihc_prediction"] = synapse_ihc_prediction_name(
            placeholder_values["stain_synapses"], placeholder_values["synapse_version"],
            placeholder_values["stain_IHC"], placeholder_values["ihc_version"])

    # The prediction is masked with the IHC segmentation, so every step of the group depends on the
    # IHC model version as well and writes into the joined folder.
    if group == "synapses":
        if "synapse_ihc_prediction" not in placeholder_values:
            raise ValueError(f"The template {template_name} needs the 'ihc_version' parameter, "
                             "which selects the IHC segmentation the prediction is masked with.")
        placeholder_values["prediction_dir"] = placeholder_values["synapse_ihc_prediction"]

    with open(template_file, "r") as myfile:
        template_placeholders = placeholders_in(myfile.read())
    if group is not None and f"{group.lower()}_{WATERSHED_PLACEHOLDER}" in template_placeholders:
        # A parameter overrides a watershed value of the model, e.g. to tune one cochlea.
        model = placeholder_values["model"]
        model_values = watershed_parameters(model)
        if model_values is None:
            model_values = dict(WATERSHED_DEFAULTS.get(group, {}))
            defaults = {key: value for key, value in model_values.items()
                        if f"{group.lower()}_{key}" not in placeholder_values}
            if defaults and group in WATERSHED_NOTE_GROUPS:
                reason = (f"the watershed parameter file {watershed_parameter_file(model)} does not exist"
                          if os.path.exists(model) else f"the model {model} does not exist")
                default_text = ", ".join(f"{key} {value}" for key, value in defaults.items())
                notes.append(f"{step_name}: {reason}, so the job uses the defaults of {group}: {default_text}.")
        for key, value in model_values.items():
            placeholder_values.setdefault(f"{group.lower()}_{key}", value)
    if group is not None and f"{group.lower()}_{MASK_PLACEHOLDER}" in template_placeholders:
        placeholder_values.update(mask_parameters(placeholder_values, group.lower()))
    if group == "synapses" and SYNAPSE_THRESHOLD_PLACEHOLDER in template_placeholders:
        placeholder_values[SYNAPSE_THRESHOLD_PLACEHOLDER] = synapse_threshold(placeholder_values)

    if time_rule is not None and not time_given:
        notes.append(apply_time_rule(placeholder_values, time_rule, step_name))

    measure_stain = None
    if MEASURE_STAIN_KEY in template_placeholders:
        if group is None:
            raise ValueError(f"The template {template_name} measures a stain on the segmentation of a group. "
                             "Give the group in its row of the steps file, or with --group.")
        if MEASURE_STAIN_KEY not in placeholder_values and MEASURE_STAINS_KEY in placeholder_values:
            raise ValueError(f"'{MEASURE_STAINS_KEY}' gives one job per stain only for a single job of -i, "
                             "not for a step of a pipeline.")
        measure_stain = placeholder_values.setdefault(MEASURE_STAIN_KEY, placeholder_values["stain"])
        placeholder_values[MEASURE_NAME_PLACEHOLDER] = "_".join(
            name.replace("_", "-") for name in (measure_stain, placeholder_values["prediction_dir"]))

    # The group enters the name of a template which serves more than one group. A stain which is not
    # the default of the group and the model version enter the names of every job with a group. So
    # the runs of two groups, two stains or two model versions do not share an archive folder. The
    # object measures add the measured stain, so each job of `split_job()` gets its own archive folder.
    # The Slurm job name is the same name with '-', so it names the same parts.
    name_parts = [part for part in (job_stain(group, placeholder_values.get("stain")),
                                    job_version(group, placeholder_values), measure_stain) if part]

    script_str = step_name
    if pipeline_group is not None and step_group is None:
        script_str = f"{script_str}_{pipeline_group}"
    script_str = "_".join([script_str] + name_parts)
    placeholder_values["job_name"] = script_str.replace("_", "-") + "_" + "-".join(cochlea.split("_"))

    metadata = {"cochlea": cochlea}
    if group is not None:
        metadata.update(stains=job_stains(group, placeholder_values), models=job_models(group, placeholder_values))
    if measure_stain is not None:
        metadata[MEASURE_STAIN_KEY] = measure_stain

    return placeholder_values, f"{script_str}_{short_cochlea_name(cochlea)}", notes, metadata


def check_prediction_absent(
    template_file: str,
    sbatch_file: str,
) -> list:
    """Return a message if a mask or an apply step finds the result of a previous run.

    The blocks of the prediction are split over the tasks of the job array, so a second run over an
    existing 'predictions.zarr' leaves a mix of two runs which no later step can detect. A mask step
    keeps an existing 'mask.zarr', so a mask which a timeout left incomplete is never rebuilt.

    Args:
        template_file: Path of the template.
        sbatch_file: Path of the generated sbatch script.

    Returns:
        list: Warning messages. The list is empty if the step may run.
    """
    step = os.path.basename(template_file).split("_")[0]
    if step == "apply":
        result, message = SEGMENTATION_INPUT, "the prediction of a previous run exists: {}"
    elif step == "mask":
        result, message = MASK, ("the mask of a previous run exists and is reused as it is: {}. "
                                 "Remove it if its job did not complete.")
    else:
        return []

    output_folder = job_variables(sbatch_file).get("OUTPUT_FOLDER")
    if output_folder is None:
        return []

    path = os.path.join(output_folder, result)
    if not path_exists(path):
        return []

    return [message.format(path)]


def check_rclone_remotes(
    sbatch_files: list,
) -> list:
    """Return a message for each rclone remote of a transfer job which the rclone config does not hold.

    Without the remote, the transfer fails only after the steps before it have run.

    Args:
        sbatch_files: Paths of the generated sbatch scripts.

    Returns:
        list: Warning messages. The list is empty if the rclone config holds every remote.
    """
    remotes = {job_variables(sbatch_file).get("S3_REMOTE", "").split(":")[0] for sbatch_file in sbatch_files}
    remotes.discard("")
    if not remotes:
        return []

    configured = rclone_config_remotes()
    return [f"the rclone config {rclone_config_file()} has no remote '{remote}', which the transfer to the S3 "
            "bucket needs. See doc/hpc_02_data_transfer.md." for remote in sorted(remotes) if remote not in configured]


def check_steps(
    template_files: list,
    sbatch_files: list,
) -> list:
    """Return the warnings of the project for the steps of a chain.

    A job without an INPUT is a segmentation job. Its input is the prediction of the apply step
    inside OUTPUT_FOLDER. Only the first step is checked for it, because the input of a later step
    is produced by its predecessor.

    Args:
        template_files: Paths of the templates.
        sbatch_files: Paths of the generated sbatch scripts, in the same order.

    Returns:
        list: Warning messages. The list is empty if every step may run.
    """
    messages = []

    variables = job_variables(sbatch_files[0])
    output_folder = variables.get("OUTPUT_FOLDER")
    if "INPUT" not in variables and output_folder is not None:
        prediction = os.path.join(output_folder, SEGMENTATION_INPUT)
        if not path_exists(prediction):
            messages.append(f"the prediction of the apply step does not exist: {prediction}")

    # 'cleanup_input' removes only the setup of one stain from an n5, so the n5 can exist without the
    # input key. A key with '$' is set in a loop of the job, as in 'mobie_add_image'.
    input_path, input_key = variables.get("INPUT"), variables.get("INPUT_KEY")
    if (input_path is not None and input_key is not None and "$" not in input_key and
            path_exists(input_path) and not path_exists(os.path.join(input_path, input_key))):
        messages.append(f"the input of the job holds no {input_key}: {input_path}")

    for template_file, sbatch_file in zip(template_files, sbatch_files):
        messages += check_prediction_absent(template_file, sbatch_file)

    messages += check_rclone_remotes(sbatch_files)

    return messages
