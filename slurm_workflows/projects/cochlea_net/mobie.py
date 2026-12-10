#!/usr/bin/python
# -- coding: utf-8 --
"""author: Martin Schilling (martin.schilling@med.uni-goettingen.de), 2025

Access to the `project.json` and the `dataset.json` files of a MoBIE project. The S3 files list the
datasets and the sources of every local MoBIE project, so a local file must not replace them.

MoBIE names the viewer and its data format. `mobie` names the Python package of mobie-utils-python,
which writes the data of a MoBIE project.
"""
import copy
import csv
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import time
from typing import Optional

PROJECT_FILE = "project.json"

# Reads of a JSON file, and the delay between them in seconds, see `read_json()`.
READ_ATTEMPTS = 5
READ_DELAY = 2

# A dataset is a top-level folder of the project which holds this file.
DATASET_FILE = "dataset.json"

# Data folders of a dataset, which `mobie` names after the source.
IMAGE_DIR = "images/ome-zarr"
TABLE_DIR = "tables"
OME_ZARR = ".ome.zarr"
TABLE_FILE = "default.tsv"

# Contrast limits of a rebuilt image source, by the byte size of its unsigned dtype. 1400 replaces
# the uint16 maximum 65535, as `with_contrast_limits()` does.
CONTRAST_LIMITS = {1: [0, 255], 2: [0, 1400]}

# `mobie` gives a uint16 image the contrast limits [0, 65535], so the image looks dark.
UINT16_MAX = 65535

# Display and menu of the view which `mobie` creates for a new source.
DISPLAYS = {"image": "imageDisplay", "segmentation": "segmentationDisplay", "spots": "spotDisplay"}
MENUS = {"image": "images", "segmentation": "segmentations", "spots": "spots"}

# Name of a synapse source, e.g. 'synapse_v3_ihc_v11' or 'CTBP2_synapse_v3'. cochlea-net reads a
# synapse source by its name, so a deviation such as 'synapses_v3_IHC_v11' causes a KeyError there.
# Keep it in line with SYNAPSE_SOURCE of the cochlea-net deployment. test_inputs.py checks this.
SYNAPSE_NAME = re.compile(r"([A-Za-z0-9]+_)?synapse(_[a-z0-9_]+)?")


def tmp_file(name: str) -> str:
    # Two jobs which run at the same time must not share the temporary copy.
    jobid = os.environ.get("SLURM_JOB_ID")
    return f"tmp_{jobid}_{name}" if jobid else f"tmp_{name}"


def rclone(
    args: list,
) -> str:
    """Run an rclone command.

    Args:
        args: Arguments of rclone, e.g. ['cat', 'remote:bucket/project.json'].

    Returns:
        str: The standard output.
    """
    if shutil.which("rclone") is None:
        raise ValueError("rclone was not found. Run 'module load rclone' first.")
    result = subprocess.run(["rclone"] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True)
    if result.returncode != 0:
        raise ValueError(f"rclone {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def read_json(
    path: str,
) -> dict:
    """Read a JSON file, which a `mobie` job of a parallel pipeline can write at the same time.

    `mobie` writes a metadata file in place, so a read during the write gives an empty or a
    truncated file. The write takes milliseconds, so the file is read again after `READ_DELAY`.

    Args:
        path: Path of the file.

    Returns:
        dict: The content.

    Raises:
        ValueError: If the file holds no valid JSON after `READ_ATTEMPTS` reads.
    """
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            with open(path, "r") as myfile:
                return json.load(myfile)
        except ValueError as exc:
            if attempt == READ_ATTEMPTS:
                raise ValueError(f"{path} holds no valid JSON after {READ_ATTEMPTS} reads: {exc}")
            time.sleep(READ_DELAY)


def write_json(
    path: str,
    content: dict,
) -> None:
    # Same format as 'write_metadata' of `mobie`, so that a file changes only by its content. The
    # rename replaces the file at once, so a job which reads it never sees a part of it.
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w") as myfile:
            json.dump(content, myfile, indent=2, sort_keys=True)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def set_datasets(
    project: dict,
    datasets: list,
) -> dict:
    """Return a copy of the project metadata with a new dataset list.

    Args:
        project: Content of a `project.json`.
        datasets: The new dataset names.

    Returns:
        dict: The project metadata. Only the dataset list differs.
    """
    default = project.get("defaultDataset")
    if default is not None and default not in datasets:
        raise ValueError(f"The default dataset {default} is not in the new dataset list. "
                         f"Change 'defaultDataset' of {PROJECT_FILE} first.")
    return dict(project, datasets=datasets)


def describe_change(
    before: list,
    after: list,
) -> str:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    return f"added: {', '.join(added) or 'none'}; removed: {', '.join(removed) or 'none'}"


def local_datasets(
    mobie_project: str,
) -> list:
    """Return the datasets of a local MoBIE project.

    Args:
        mobie_project: Root of the local MoBIE project.

    Returns:
        list: Sorted names of the folders which hold a `dataset.json`.
    """
    return sorted(name for name in os.listdir(mobie_project)
                  if os.path.isfile(os.path.join(mobie_project, name, DATASET_FILE)))


def s3_datasets(
    s3_remote: str,
) -> list:
    """Return the datasets of the MoBIE project in the S3 bucket.

    Args:
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.

    Returns:
        list: Sorted names of the folders which hold a `dataset.json`.
    """
    # Depth 2 reads only the top level of each dataset folder, not the chunks of the OME-Zarr data.
    output = rclone(["lsf", "--files-only", "--max-depth", "2", "--include", f"/*/{DATASET_FILE}", s3_remote])
    return sorted(line.split("/")[0] for line in output.splitlines() if line)


def update_s3_json(
    mobie_project: str,
    remote_file: str,
    change,
    exists: bool = True,
) -> tuple:
    """Change a JSON file in the S3 bucket.

    The S3 file is copied to `<mobie_project>/tmp_<JobID>_<file name>`, edited and copied back.
    Outside of a Slurm job, the copy is `tmp_<file name>`. The local copy is removed afterwards.

    Args:
        mobie_project: Root of the local MoBIE project.
        remote_file: The file in the bucket, in the form 'remote:bucket/path'.
        change: Function which returns the new content for the current one, or for None if the
            file does not exist. It must not change its argument.
        exists: Whether the S3 file exists.

    Returns:
        tuple: The content before and after the change. If they are equal, nothing was uploaded.
    """
    local_file = os.path.join(mobie_project, tmp_file(os.path.basename(remote_file)))

    try:
        before = None
        if exists:
            rclone(["copyto", remote_file, local_file])
            before = read_json(local_file)

        after = change(before)
        if after == before:
            return before, after

        write_json(local_file, after)

        # The S3 file can change during the job, e.g. by the transfer of another job. An upload
        # would drop that change. The change keeps all other entries, so the upload then differs
        # from the S3 file by the change alone.
        # ponytail: S3 has no lock. A write by another job between this check and the upload is
        # still lost. The window is about one second. A new file is not checked.
        if exists and json.loads(rclone(["cat", remote_file])) != before:
            raise ValueError(f"{remote_file} changed during the job. Nothing was uploaded.")

        rclone(["copyto", local_file, remote_file])
        return before, after

    finally:
        if os.path.exists(local_file):
            os.remove(local_file)


def update_s3_project(
    mobie_project: str,
    s3_remote: str,
    new_datasets,
) -> None:
    """Change the dataset list of the `project.json` in the S3 bucket.

    Args:
        mobie_project: Root of the local MoBIE project, which holds the temporary copy.
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
        new_datasets: Function which returns the new dataset list for the current one.
    """
    def change(project):
        datasets = new_datasets(project["datasets"])
        return project if datasets == project["datasets"] else set_datasets(project, datasets)

    before, after = update_s3_json(mobie_project, f"{s3_remote}/{PROJECT_FILE}", change)
    if after == before:
        print(f"The {PROJECT_FILE} of the S3 bucket is up to date.")
    else:
        print(f"Updated the {PROJECT_FILE} of the S3 bucket, {describe_change(before['datasets'], after['datasets'])}.")


def add_s3_dataset(
    mobie_project: str,
    s3_remote: str,
    dataset: str,
) -> None:
    """Add a dataset to the `project.json` of the S3 bucket, if the file does not list it yet.

    Args:
        mobie_project: Root of the local MoBIE project.
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
        dataset: Name of the dataset to add.
    """
    update_s3_project(mobie_project, s3_remote,
                      lambda datasets: datasets if dataset in datasets else sorted(datasets + [dataset]))


def generate_s3_project(
    mobie_project: str,
    s3_remote: str,
) -> None:
    """Set the dataset list of the `project.json` in the S3 bucket to the dataset folders of the bucket.

    Args:
        mobie_project: Root of the local MoBIE project.
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
    """
    update_s3_project(mobie_project, s3_remote, lambda datasets: s3_datasets(s3_remote))


def generate_local_project(
    mobie_project: str,
) -> None:
    """Set the dataset list of the local `project.json` to the dataset folders of the local project.

    Args:
        mobie_project: Root of the local MoBIE project.
    """
    path = os.path.join(mobie_project, PROJECT_FILE)
    project = read_json(path)

    datasets = local_datasets(mobie_project)
    if datasets == project["datasets"]:
        print(f"{path} is up to date.")
        return

    write_json(path, set_datasets(project, datasets))
    print(f"Updated {path}, {describe_change(project['datasets'], datasets)}.")


def s3_data(
    s3_remote: str,
    dataset: str,
) -> set:
    """Return the data folders of a dataset in the S3 bucket.

    Args:
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
        dataset: Name of the dataset.

    Returns:
        set: Paths relative to the dataset folder: each 'images/ome-zarr/<name>.ome.zarr', and each
            'tables/<name>' which holds a 'default.tsv'.
    """
    # Depth 3 reaches 'images/ome-zarr/<name>.ome.zarr' and 'tables/<name>/default.tsv', but not the chunks.
    output = rclone(["lsf", "--max-depth", "3", f"{s3_remote}/{dataset}"])
    paths = [line.rstrip("/") for line in output.splitlines() if line]
    images = {path for path in paths if os.path.dirname(path) == IMAGE_DIR and path.endswith(OME_ZARR)}
    tables = {os.path.dirname(path) for path in paths
              if os.path.dirname(os.path.dirname(path)) == TABLE_DIR and os.path.basename(path) == TABLE_FILE}
    return images | tables


def source_image_path(
    entry: dict,
    dataset: str,
) -> Optional[str]:
    """Return the OME-Zarr folder of a source in the S3 bucket, relative to the dataset folder.

    The folder name can differ from the source name, e.g. the source 'PV' of M_LR_000169_R lists
    'images/ome-zarr/PV_resized.ome.zarr'. The templates 'download_image' and 'cleanup_input' use the
    same rule.

    Args:
        entry: Entry of the source in the 'sources' of a `dataset.json`.
        dataset: Name of the dataset.

    Returns:
        str: The OME-Zarr folder, or None if the source has no image data.
    """
    image_data = next(iter(entry.values()), {}).get("imageData", {})
    if "ome.zarr.s3" in image_data:
        # MoBIE reads the image data of the S3 project from this address, not from 'relativePath'.
        path = image_data["ome.zarr.s3"]["s3Address"].split(f"/{dataset}/", 1)[-1]
    elif "ome.zarr" in image_data:
        path = image_data["ome.zarr"]["relativePath"]
    else:
        return None
    return path.rstrip("/")


def source_paths(
    entry: dict,
    dataset: str,
) -> list:
    """Return the data folders of a source in the S3 bucket, relative to the dataset folder.

    Args:
        entry: Entry of the source in the 'sources' of a `dataset.json`.
        dataset: Name of the dataset.

    Returns:
        list: The OME-Zarr folder and the table folder, if the source has them.
    """
    image = source_image_path(entry, dataset)
    paths = [] if image is None else [image]
    table = next(iter(entry.values())).get("tableData", {}).get("tsv")
    if table:
        paths.append(table["relativePath"].rstrip("/"))
    return paths


def unlisted_data(
    metadata: dict,
    dataset: str,
    data: set,
) -> list:
    """Return the data folders of a dataset which no source of its `dataset.json` lists.

    Args:
        metadata: Content of the `dataset.json`.
        dataset: Name of the dataset.
        data: Output of `s3_data()`.

    Returns:
        list: Sorted paths relative to the dataset folder.
    """
    listed = {path for entry in metadata["sources"].values() for path in source_paths(entry, dataset)}
    return sorted(data - listed)


def check_dataset(
    metadata: dict,
    dataset: str,
    data: set,
) -> list:
    """Return a message for each mismatch between a `dataset.json` and the data folders of its dataset.

    Args:
        metadata: Content of the `dataset.json`.
        dataset: Name of the dataset.
        data: Output of `s3_data()`.

    Returns:
        list: The messages. The list is empty if the file and the data match.
    """
    messages = [f"no source lists the data {path}" for path in unlisted_data(metadata, dataset, data)]
    for name, entry in sorted(metadata["sources"].items()):
        messages += [f"the source {name} lists the missing data {path}"
                     for path in source_paths(entry, dataset) if path not in data]
        if "synapse" in name.lower() and not SYNAPSE_NAME.fullmatch(name):
            messages.append(f"the synapse source {name} has no name of the form "
                            "[<stain>_]synapse_<lowercase suffix>, e.g. synapse_v3_ihc_v11")

    # A region display maps regions to sources, so only a list of source names is checked.
    for name, view in sorted(metadata["views"].items()):
        shown = {source for display in view.get("sourceDisplays", []) for settings in display.values()
                 if isinstance(settings.get("sources"), list) for source in settings["sources"]}
        messages += [f"the view {name} shows the missing source {source}"
                     for source in sorted(shown - set(metadata["sources"]))]

    default = metadata["views"].get("default")
    if default is not None and not any(DISPLAYS["image"] in display for display in default.get("sourceDisplays", [])):
        messages.append("the default view shows no image")
    return messages


def check_s3_datasets(
    s3_remote: str,
) -> None:
    """Print the mismatches between the `dataset.json` and the data folders of each dataset in the S3 bucket.

    Args:
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
    """
    datasets = s3_datasets(s3_remote)
    mismatches = 0
    for dataset in datasets:
        metadata = json.loads(rclone(["cat", f"{s3_remote}/{dataset}/{DATASET_FILE}"]))
        messages = check_dataset(metadata, dataset, s3_data(s3_remote, dataset))
        for message in messages:
            print(f"{dataset}: {message}")
        mismatches += bool(messages)
    print(f"{mismatches} of {len(datasets)} datasets have a mismatch.")


def s3_address(
    s3_remote: str,
    service_endpoint: str,
    dataset: str,
    path: str,
) -> str:
    """Return the address from which MoBIE reads the OME-Zarr data of a source in the S3 bucket.

    The rule is the same as in 'mobie.add_remote_metadata'.

    Args:
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
        service_endpoint: URL of the S3 service, e.g. 'https://s3.fs.gwdg.de'.
        dataset: Name of the dataset.
        path: The OME-Zarr folder, relative to the dataset folder.

    Returns:
        str: The address, e.g. 'https://s3.fs.gwdg.de/bucket/<dataset>/images/ome-zarr/PV.ome.zarr'.
    """
    bucket_path = s3_remote.split(":", 1)[1]
    return f"{service_endpoint.rstrip('/')}/{bucket_path}/{posixpath.normpath(f'{dataset}/{path}')}"


def with_s3_address(
    entry: dict,
    s3_remote: str,
    service_endpoint: str,
    dataset: str,
) -> dict:
    """Return a copy of a source entry, in which the OME-Zarr data also has its address in the S3 bucket.

    The 'ome.zarr.s3' entry comes from the 'relativePath' of the 'ome.zarr' entry and replaces an
    existing one, as in 'mobie.add_remote_metadata'. An entry without 'ome.zarr' data, e.g. a spot
    source, does not change.

    Args:
        entry: Entry of the source in the 'sources' of a `dataset.json`.
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
        service_endpoint: URL of the S3 service, e.g. 'https://s3.fs.gwdg.de'.
        dataset: Name of the dataset.

    Returns:
        dict: The new entry.
    """
    new_entry = copy.deepcopy(entry)
    image_data = next(iter(new_entry.values()), {}).get("imageData", {})
    storage = image_data.get("ome.zarr")
    if storage is not None:
        s3_storage = {"s3Address": s3_address(s3_remote, service_endpoint, dataset, storage["relativePath"])}
        if "channel" in storage:
            s3_storage["channel"] = storage["channel"]
        image_data["ome.zarr.s3"] = s3_storage
    return new_entry


def with_contrast_limits(
    view: dict,
) -> dict:
    """Return a copy of a view, in which an image display has the upper contrast limit 1400, not 65535.

    Args:
        view: Entry of the view in the 'views' of a `dataset.json`.

    Returns:
        dict: The new view.
    """
    new_view = copy.deepcopy(view)
    for display in new_view.get("sourceDisplays", []):
        limits = display.get(DISPLAYS["image"], {}).get("contrastLimits")
        if limits and limits[-1] == UINT16_MAX:
            limits[-1] = CONTRAST_LIMITS[2][1]
    return new_view


def add_s3_sources(
    mobie_project: str,
    s3_remote: str,
    dataset: str,
    names: list,
    service_endpoint: str,
) -> None:
    """Copy sources of the local `dataset.json` into the `dataset.json` of the S3 bucket.

    Only the named sources and their views are copied. They replace a source of the same name. The
    copy of a source with OME-Zarr data gets the address of the data in the bucket, see
    `with_s3_address()`. The copy of a view gets the contrast limits of `with_contrast_limits()`.
    The local `dataset.json` does not change, so that the jobs of parallel pipelines can run at the
    same time. If the bucket holds no `dataset.json` yet, the new file also gets the default view of
    the local file. Afterwards, each mismatch between the S3 file and the data in the bucket is
    printed.

    Args:
        mobie_project: Root of the local MoBIE project.
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
        dataset: Name of the dataset.
        names: Names of the sources to copy.
        service_endpoint: URL of the S3 service, e.g. 'https://s3.fs.gwdg.de'.
    """
    local = read_json(os.path.join(mobie_project, dataset, DATASET_FILE))
    missing = [name for name in names if name not in local["sources"]]
    if missing:
        raise ValueError(f"The local {DATASET_FILE} of {dataset} has no source {', '.join(missing)}.")

    def change(remote):
        if remote is None:
            local_default = local["views"].get("default")
            default = {} if local_default is None else {"default": with_contrast_limits(local_default)}
            remote = dict(local, sources={}, views=default)
        sources = dict(remote["sources"])
        views = dict(remote["views"])
        for name in names:
            sources[name] = with_s3_address(local["sources"][name], s3_remote, service_endpoint, dataset)
            if name in local["views"]:
                views[name] = with_contrast_limits(local["views"][name])
        return dict(remote, sources=sources, views=views)

    before, after = update_s3_json(mobie_project, f"{s3_remote}/{dataset}/{DATASET_FILE}", change,
                                   exists=dataset in s3_datasets(s3_remote))
    if after == before:
        print(f"The {DATASET_FILE} of {dataset} in the S3 bucket is up to date.")
    else:
        print(f"Updated the {DATASET_FILE} of {dataset} in the S3 bucket, sources: {', '.join(names)}.")

    for message in check_dataset(after, dataset, s3_data(s3_remote, dataset)):
        print(f"Warning: {message}")


def default_view(
    source_type: str,
    name: str,
    contrast_limits: list = None,
) -> dict:
    """Return the view which `mobie` creates for a new source.

    Args:
        source_type: 'image', 'segmentation' or 'spots'.
        name: Name of the source.
        contrast_limits: Contrast limits of an image source.

    Returns:
        dict: The view.
    """
    display = {"name": name, "sources": [name]}
    if source_type == "image":
        display.update(color="white", contrastLimits=contrast_limits, opacity=1.0)
    else:
        display.update(lut="glasbey", opacity=0.5)
    return {"isExclusive": False, "sourceDisplays": [{DISPLAYS[source_type]: display}],
            "uiSelectionGroup": MENUS[source_type]}


def rebuild_source(
    s3_remote: str,
    dataset: str,
    name: str,
    data: set,
    service_endpoint: str,
) -> tuple:
    """Build the `dataset.json` entry and the view of a source from its data in the S3 bucket.

    The type comes from the data, not from the name. A spot source can carry 'IHC' in its name.
    - OME-Zarr and a table with 'label_id': segmentation.
    - A table with 'spot_id' alone: spots. `mobie` always writes this column.
    - OME-Zarr alone: image for an 8 or 16 bit unsigned dtype, segmentation for an integer dtype
      of 32 bit or more.

    Args:
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
        dataset: Name of the dataset.
        name: Name of the source, which names its data folders.
        data: Output of `s3_data()`.
        service_endpoint: URL of the S3 service, e.g. 'https://s3.fs.gwdg.de'.

    Returns:
        tuple: The entry and the view of the source.

    Raises:
        ValueError: If the data matches no source type.
    """
    dataset_remote = f"{s3_remote}/{dataset}"
    image_path = f"{IMAGE_DIR}/{name}{OME_ZARR}"
    table_path = f"{TABLE_DIR}/{name}"
    table_data = {"tsv": {"relativePath": table_path}}

    columns, rows = [], []
    if table_path in data:
        reader = csv.DictReader(io.StringIO(rclone(["cat", f"{dataset_remote}/{table_path}/{TABLE_FILE}"])),
                                delimiter="\t")
        rows = list(reader)
        columns = reader.fieldnames or []

    if image_path not in data:
        if not {"spot_id", "x", "y", "z"} <= set(columns) or not rows:
            raise ValueError(f"{table_path} holds no spot table, and there is no {image_path}")
        # mobie.add_spots without a bounding box and a reference source takes the range of the
        # coordinates, which 'mobie_add_detection' relies on.
        coordinates = [[float(row[axis]) for row in rows] for axis in "xyz"]
        entry = {"spots": {"boundingBoxMax": [max(values) for values in coordinates],
                           "boundingBoxMin": [min(values) for values in coordinates],
                           "tableData": table_data, "unit": "micrometer"}}
        return entry, default_view("spots", name)

    image_data = {"ome.zarr": {"relativePath": image_path},
                  "ome.zarr.s3": {"s3Address": s3_address(s3_remote, service_endpoint, dataset, image_path)}}

    if columns:
        if "label_id" not in columns:
            raise ValueError(f"{table_path} holds no segmentation table")
        return {"segmentation": {"imageData": image_data, "tableData": table_data}}, default_view("segmentation", name)

    # The dtype has the form '<u2': byte order, kind and byte size.
    dtype = json.loads(rclone(["cat", f"{dataset_remote}/{image_path}/s0/.zarray"]))["dtype"]
    kind, size = dtype[1], int(dtype[2:])
    if kind == "u" and size in CONTRAST_LIMITS:
        return {"image": {"imageData": image_data}}, default_view("image", name, CONTRAST_LIMITS[size])
    if kind in "ui" and size >= 4:
        return {"segmentation": {"imageData": image_data}}, default_view("segmentation", name)
    raise ValueError(f"{image_path} has the dtype {dtype}, which matches no source type")


def source_name(
    path: str,
) -> str:
    name = os.path.basename(path)
    return name[:-len(OME_ZARR)] if name.endswith(OME_ZARR) else name


def repair_s3_dataset(
    mobie_project: str,
    s3_remote: str,
    dataset: str,
    service_endpoint: str,
    default_view_source: str = None,
    output: str = None,
) -> None:
    """Add a source to the `dataset.json` of the S3 bucket for the data which no source lists.

    The entries are built from the data in the bucket with `rebuild_source()`. An existing entry
    does not change. Data which matches no source type is reported and skipped.

    Args:
        mobie_project: Root of the local MoBIE project, which holds the temporary copy.
        s3_remote: rclone remote and bucket, in the form 'remote:bucket'.
        dataset: Name of the dataset.
        service_endpoint: URL of the S3 service, e.g. 'https://s3.fs.gwdg.de'.
        default_view_source: Source whose view becomes the default view of the dataset.
        output: Write the repaired file to this path, and upload nothing.
    """
    data = s3_data(s3_remote, dataset)
    added, skipped = [], []

    def change(remote):
        sources = dict(remote["sources"])
        views = dict(remote["views"])
        for name in sorted({source_name(path) for path in unlisted_data(remote, dataset, data)}):
            if name in sources:
                skipped.append(f"{name}: the source of this name lists other data")
                continue
            try:
                sources[name], views[name] = rebuild_source(s3_remote, dataset, name, data, service_endpoint)
            except ValueError as exc:
                skipped.append(f"{name}: {exc}")
                continue
            added.append(name)

        if default_view_source is not None:
            if default_view_source not in views:
                raise ValueError(f"{dataset} has no view {default_view_source}.")
            # mobie.add_* gives a new dataset the view of its first source as the default view.
            views["default"] = dict(views[default_view_source], uiSelectionGroup="bookmark")
        return dict(remote, sources=sources, views=views)

    remote_file = f"{s3_remote}/{dataset}/{DATASET_FILE}"
    if output is not None:
        after = change(json.loads(rclone(["cat", remote_file])))
        write_json(output, after)
        print(f"Wrote the repaired {DATASET_FILE} of {dataset} to {output}. Nothing was uploaded.")
    else:
        before, after = update_s3_json(mobie_project, remote_file, change)
        print(f"The {DATASET_FILE} of {dataset} in the S3 bucket is up to date." if after == before
              else f"Updated the {DATASET_FILE} of {dataset} in the S3 bucket.")

    print(f"Added sources: {', '.join(added) or 'none'}")
    for message in skipped:
        print(f"Skipped {message}")
    for message in check_dataset(after, dataset, data):
        print(f"Remaining mismatch: {message}")
