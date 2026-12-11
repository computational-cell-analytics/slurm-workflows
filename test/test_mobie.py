#!/usr/bin/python
# -- coding: utf-8 --
"""Tests of `slurm_workflows/projects/cochlea_net/mobie.py`: the dataset list of the project.json, in the S3
bucket and local, and the sources of the dataset.json in the S3 bucket."""
import copy
import json
import os
import re
import tempfile
import unittest
from unittest import mock

from stubs import read_file, write_executable, write_file

from slurm_workflows.projects.cochlea_net import mobie

REMOTE = "remote:bucket"

# Maps 'remote:bucket/<path>' to '$STUB_BUCKET/<path>'. Supports 'copyto', 'sync', 'cat', the 'lsf --files-only'
# of s3_datasets() and the 'lsf --max-depth 3' of s3_data(). The last argument of 'lsf' is the remote. 'sync'
# removes the destination first, so that it holds no file which the source does not have.
RCLONE_STUB = f"""#!/bin/bash
to_local() {{ echo "${{1/#{REMOTE}/$STUB_BUCKET}}"; }}
while [[ "$1" == --* ]] ; do shift ; done
case "$1" in
    copyto) mkdir -p "$(dirname "$(to_local "$3")")" && cp -rT "$(to_local "$2")" "$(to_local "$3")" ;;
    sync) rm -rf "$(to_local "$3")" && mkdir -p "$(dirname "$(to_local "$3")")" &&
        cp -rT "$(to_local "$2")" "$(to_local "$3")" ;;
    cat) cat "$(to_local "$2")" ;;
    lsf)
        cd "$(to_local "${{@: -1}}")" || exit 3
        if [ "$2" = "--max-depth" ] ; then
            find . -mindepth 1 -maxdepth 3 -type d | sed 's|^\\./||; s|$|/|'
            find . -mindepth 1 -maxdepth 3 -type f | sed 's|^\\./||'
        else
            ls -d */dataset.json 2>/dev/null
        fi
        exit 0 ;;
    *) exit 1 ;;
esac
"""

PROJECT = {"datasets": ["M_LR_000226_R", "G_EK_000049_L"], "defaultDataset": "G_EK_000049_L",
           "description": "cochlea-lightsheet", "specVersion": "0.3.0"}


def other_entries(project):
    return {key: value for key, value in project.items() if key != "datasets"}


class RcloneStubTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mobie_project = os.path.join(self.tmp.name, "mobie_project")
        self.bucket = os.path.join(self.tmp.name, "bucket")
        bin_dir = os.path.join(self.tmp.name, "stub_bin")
        os.makedirs(self.mobie_project)
        os.makedirs(bin_dir)
        write_executable(os.path.join(bin_dir, "rclone"), RCLONE_STUB)
        self.remote_file = write_file(os.path.join(self.bucket, "project.json"), json.dumps(PROJECT))

        env = {"PATH": os.pathsep.join([bin_dir, "/usr/bin", "/bin"]), "STUB_BUCKET": self.bucket}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()


class ProjectTest(RcloneStubTest):

    def add_dataset_folders(self, root, names):
        for name in names:
            write_file(os.path.join(root, name, "dataset.json"), "{}")

    def test_new_dataset_is_added_in_order(self):
        mobie.add_s3_dataset(self.mobie_project, REMOTE, "M_AMD_000058_L")

        remote = json.loads(read_file(self.remote_file))
        self.assertEqual(remote["datasets"], ["G_EK_000049_L", "M_AMD_000058_L", "M_LR_000226_R"])
        self.assertEqual(other_entries(remote), other_entries(PROJECT))
        self.assertEqual(os.listdir(self.mobie_project), [])

    def test_listed_dataset_gives_no_upload(self):
        before = read_file(self.remote_file)

        mobie.add_s3_dataset(self.mobie_project, REMOTE, "G_EK_000049_L")

        self.assertEqual(read_file(self.remote_file), before)
        self.assertEqual(os.listdir(self.mobie_project), [])

    def test_copy_of_a_slurm_job_holds_the_jobid(self):
        with mock.patch.dict(os.environ, {"SLURM_JOB_ID": "123"}):
            with mock.patch("slurm_workflows.projects.cochlea_net.mobie.rclone", wraps=mobie.rclone) as rclone_mock:
                mobie.add_s3_dataset(self.mobie_project, REMOTE, "M_AMD_000058_L")

        local_file = os.path.join(self.mobie_project, "tmp_123_project.json")
        self.assertEqual(rclone_mock.call_args_list[0][0][0], ["copyto", f"{REMOTE}/project.json", local_file])
        self.assertEqual(os.listdir(self.mobie_project), [])

    def test_missing_rclone(self):
        with mock.patch.dict(os.environ, {"PATH": self.mobie_project}):
            with self.assertRaisesRegex(ValueError, "module load rclone"):
                mobie.rclone(["cat", f"{REMOTE}/project.json"])

    def test_change_of_the_remote_file_during_the_job_stops_the_upload(self):
        concurrent = json.dumps(dict(PROJECT, datasets=PROJECT["datasets"] + ["M_AMD_000059_R"]))
        real_rclone = mobie.rclone

        def rclone_with_concurrent_write(args):
            if args[0] == "cat":
                write_file(self.remote_file, concurrent)
            return real_rclone(args)

        with mock.patch("slurm_workflows.projects.cochlea_net.mobie.rclone", side_effect=rclone_with_concurrent_write):
            with self.assertRaises(ValueError):
                mobie.add_s3_dataset(self.mobie_project, REMOTE, "M_AMD_000058_L")

        self.assertEqual(read_file(self.remote_file), concurrent)
        self.assertEqual(os.listdir(self.mobie_project), [])

    def test_generate_s3_sets_the_dataset_folders_of_the_bucket(self):
        # M_LR_000226_R is listed, but has no folder.
        self.add_dataset_folders(self.bucket, ["M_AMD_000058_L", "G_EK_000049_L"])

        mobie.generate_s3_project(self.mobie_project, REMOTE)

        remote = json.loads(read_file(self.remote_file))
        self.assertEqual(remote["datasets"], ["G_EK_000049_L", "M_AMD_000058_L"])
        self.assertEqual(other_entries(remote), other_entries(PROJECT))
        self.assertEqual(os.listdir(self.mobie_project), [])

    def test_generate_keeps_the_default_dataset(self):
        self.add_dataset_folders(self.bucket, ["M_AMD_000058_L"])
        before = read_file(self.remote_file)

        with self.assertRaises(ValueError):
            mobie.generate_s3_project(self.mobie_project, REMOTE)

        self.assertEqual(read_file(self.remote_file), before)

    def test_generate_local_sets_the_local_dataset_folders(self):
        project_file = write_file(os.path.join(self.mobie_project, "project.json"), json.dumps(PROJECT))
        self.add_dataset_folders(self.mobie_project, ["M_AMD_000058_L", "G_EK_000049_L"])
        os.makedirs(os.path.join(self.mobie_project, "no_dataset"))
        bucket_before = read_file(self.remote_file)

        mobie.generate_local_project(self.mobie_project)

        local = json.loads(read_file(project_file))
        self.assertEqual(local["datasets"], ["G_EK_000049_L", "M_AMD_000058_L"])
        self.assertEqual(other_entries(local), other_entries(PROJECT))
        self.assertEqual(read_file(self.remote_file), bucket_before)
        self.assertEqual(sorted(os.listdir(self.mobie_project)),
                         ["G_EK_000049_L", "M_AMD_000058_L", "no_dataset", "project.json"])


class JsonFileTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "dataset.json")

    def test_read_during_a_write_of_mobie_reads_again(self):
        # mobie truncates the file first, then writes the content.
        write_file(self.path, "")

        with mock.patch.object(mobie.time, "sleep", side_effect=lambda _: write_file(self.path, '{"a": 1}')) as sleep:
            self.assertEqual(mobie.read_json(self.path), {"a": 1})

        self.assertEqual(sleep.call_count, 1)

    def test_invalid_file_names_the_file(self):
        write_file(self.path, '{"a": ')

        with mock.patch.object(mobie.time, "sleep") as sleep:
            with self.assertRaisesRegex(ValueError, f"^{re.escape(self.path)} holds no valid JSON"):
                mobie.read_json(self.path)

        self.assertEqual(sleep.call_count, mobie.READ_ATTEMPTS - 1)

    def test_write_replaces_the_file_at_once(self):
        write_file(self.path, '{"a": 1}')

        with mock.patch.object(mobie.os, "replace", wraps=os.replace) as replace:
            mobie.write_json(self.path, {"b": 2})

        self.assertEqual(replace.call_args[0][1], self.path)
        self.assertEqual(json.loads(read_file(self.path)), {"b": 2})
        self.assertEqual(os.listdir(self.tmp.name), ["dataset.json"])

    def test_failed_write_keeps_the_file(self):
        write_file(self.path, '{"a": 1}')

        with self.assertRaises(TypeError):
            mobie.write_json(self.path, {"b": object()})

        self.assertEqual(read_file(self.path), '{"a": 1}')
        self.assertEqual(os.listdir(self.tmp.name), ["dataset.json"])


DATASET = "M_AMD_000127_L"

# The trailing slash is removed from the address.
SERVICE_ENDPOINT = "https://s3.example.org/"

SPOT_TABLE = "spot_id\tx\ty\tz\n1.0000\t583.6800\t291.4600\t23.9400\n2.0000\t6.0800\t1527.2200\t1341.0200\n"
LABEL_TABLE = "label_id\tanchor_x\tanchor_y\tanchor_z\n1\t891.2\t818.8\t41.7\n"


def segmentation(name):
    return {"segmentation": {"imageData": {"ome.zarr": {"relativePath": f"images/ome-zarr/{name}.ome.zarr"}},
                             "tableData": {"tsv": {"relativePath": f"tables/{name}"}}}}


def s3_storage(folder):
    return {"s3Address": f"https://s3.example.org/bucket/{DATASET}/images/ome-zarr/{folder}.ome.zarr"}


def dataset_json(names, default):
    return {"is2D": False, "sources": {name: segmentation(name) for name in names},
            "views": dict({name: mobie.default_view("segmentation", name) for name in names},
                          default=dict(mobie.default_view("segmentation", default), uiSelectionGroup="bookmark"))}


class DatasetTest(RcloneStubTest):

    def remote_path(self, *parts):
        return os.path.join(self.bucket, DATASET, *parts)

    def add_segmentation_data(self, name, dtype="<u8"):
        write_file(self.remote_path("images", "ome-zarr", f"{name}.ome.zarr", "s0", ".zarray"),
                   json.dumps({"dtype": dtype}))
        write_file(self.remote_path("tables", name, "default.tsv"), LABEL_TABLE)

    def test_named_sources_are_added_to_the_s3_dataset(self):
        write_file(self.remote_path("dataset.json"), json.dumps(dataset_json(["IHC_v11", "SGN_v2"], "IHC_v11")))
        local = dataset_json(["SGN_v2", "SGN_v3", "IHC_v4"], "SGN_v2")
        local["sources"]["SGN_v2"]["segmentation"]["description"] = "new"
        local_file = write_file(os.path.join(self.mobie_project, DATASET, "dataset.json"), json.dumps(local))

        mobie.add_s3_sources(self.mobie_project, REMOTE, DATASET, ["SGN_v2", "SGN_v3"], SERVICE_ENDPOINT)

        remote = json.loads(read_file(self.remote_path("dataset.json")))
        self.assertEqual(sorted(remote["sources"]), ["IHC_v11", "SGN_v2", "SGN_v3"])
        expected = copy.deepcopy(local["sources"]["SGN_v2"])
        expected["segmentation"]["imageData"]["ome.zarr.s3"] = s3_storage("SGN_v2")
        self.assertEqual(remote["sources"]["SGN_v2"], expected)
        self.assertEqual(remote["views"]["default"], dataset_json([], "IHC_v11")["views"]["default"])
        self.assertEqual(json.loads(read_file(local_file)), local)
        self.assertEqual(os.listdir(self.mobie_project), [DATASET])

    def test_new_s3_dataset_gets_the_named_sources_and_the_local_default_view(self):
        local = dataset_json(["PV", "SGN_v3"], "PV")
        write_file(os.path.join(self.mobie_project, DATASET, "dataset.json"), json.dumps(local))

        mobie.add_s3_sources(self.mobie_project, REMOTE, DATASET, ["PV"], SERVICE_ENDPOINT)

        remote = json.loads(read_file(self.remote_path("dataset.json")))
        self.assertEqual(sorted(remote["sources"]), ["PV"])
        self.assertEqual(remote["views"], {"PV": local["views"]["PV"], "default": local["views"]["default"]})

    def test_s3_copy_of_a_source_gets_the_address_of_its_data(self):
        local = dataset_json(["IHC_v12-2", "PV"], "PV")
        # As in mobie.add_remote_metadata, an old address is replaced and the channel is kept.
        local["sources"]["IHC_v12-2"]["segmentation"]["imageData"]["ome.zarr.s3"] = {"s3Address": "https://old.org/x"}
        local["sources"]["PV"]["segmentation"]["imageData"]["ome.zarr"] = {
            "relativePath": "images/ome-zarr/PV_resized.ome.zarr/", "channel": 1}
        local["sources"]["synapse_v3"] = {"spots": {"tableData": {"tsv": {"relativePath": "tables/synapse_v3"}}}}
        local_file = write_file(os.path.join(self.mobie_project, DATASET, "dataset.json"), json.dumps(local))
        local_text = read_file(local_file)

        mobie.add_s3_sources(self.mobie_project, REMOTE, DATASET, ["IHC_v12-2", "PV", "synapse_v3"], SERVICE_ENDPOINT)

        sources = json.loads(read_file(self.remote_path("dataset.json")))["sources"]
        self.assertEqual(sources["IHC_v12-2"]["segmentation"]["imageData"]["ome.zarr.s3"], s3_storage("IHC_v12-2"))
        self.assertEqual(sources["PV"]["segmentation"]["imageData"],
                         {"ome.zarr": local["sources"]["PV"]["segmentation"]["imageData"]["ome.zarr"],
                          "ome.zarr.s3": dict(s3_storage("PV_resized"), channel=1)})
        self.assertEqual(sources["synapse_v3"], local["sources"]["synapse_v3"])
        # Parallel transfer jobs only read the local file.
        self.assertEqual(read_file(local_file), local_text)

    def test_s3_copy_of_an_image_view_gets_the_upper_contrast_limit_1400(self):
        local = dataset_json(["SGN_v3"], "SGN_v3")
        local["sources"]["PV"] = {"image": {"imageData": {"ome.zarr": {"relativePath": "images/ome-zarr/PV.ome.zarr"}}}}
        local["views"]["PV"] = mobie.default_view("image", "PV", [0, 65535])
        local["views"]["default"] = dict(local["views"]["PV"], uiSelectionGroup="bookmark")
        local_file = write_file(os.path.join(self.mobie_project, DATASET, "dataset.json"), json.dumps(local))
        local_text = read_file(local_file)

        mobie.add_s3_sources(self.mobie_project, REMOTE, DATASET, ["PV", "SGN_v3"], SERVICE_ENDPOINT)

        views = json.loads(read_file(self.remote_path("dataset.json")))["views"]
        for name in ["PV", "default"]:
            self.assertEqual(views[name]["sourceDisplays"][0]["imageDisplay"]["contrastLimits"], [0, 1400])
        self.assertEqual(views["SGN_v3"], local["views"]["SGN_v3"])
        self.assertEqual(read_file(local_file), local_text)
        # Only the uint16 maximum is replaced.
        view = mobie.default_view("image", "PV", [0, 255])
        self.assertEqual(mobie.with_contrast_limits(view), view)

    def test_repair_builds_the_unlisted_sources_from_the_data(self):
        before = dataset_json(["IHC_v11"], "IHC_v11")
        write_file(self.remote_path("dataset.json"), json.dumps(before))
        self.add_segmentation_data("IHC_v11")
        self.add_segmentation_data("SGN_v3")
        write_file(self.remote_path("images", "ome-zarr", "PV.ome.zarr", "s0", ".zarray"), json.dumps({"dtype": "<u2"}))
        write_file(self.remote_path("tables", "synapse_v3_ihc_v9", "default.tsv"), SPOT_TABLE)
        # A segmentation table without image data is no spot source.
        write_file(self.remote_path("tables", "IHC", "default.tsv"), LABEL_TABLE)
        output = os.path.join(self.tmp.name, "repaired.json")

        mobie.repair_s3_dataset(self.mobie_project, REMOTE, DATASET, "https://s3.example.org/",
                                default_view_source="PV", output=output)
        self.assertEqual(json.loads(read_file(self.remote_path("dataset.json"))), before)
        mobie.repair_s3_dataset(self.mobie_project, REMOTE, DATASET, "https://s3.example.org/",
                                default_view_source="PV")

        remote = json.loads(read_file(self.remote_path("dataset.json")))
        self.assertEqual(json.loads(read_file(output)), remote)
        self.assertEqual(sorted(remote["sources"]), ["IHC_v11", "PV", "SGN_v3", "synapse_v3_ihc_v9"])
        self.assertEqual(remote["sources"]["IHC_v11"], before["sources"]["IHC_v11"])
        self.assertEqual(remote["sources"]["PV"]["image"]["imageData"]["ome.zarr.s3"]["s3Address"],
                         f"https://s3.example.org/bucket/{DATASET}/images/ome-zarr/PV.ome.zarr")
        self.assertEqual(remote["views"]["PV"]["sourceDisplays"][0]["imageDisplay"]["contrastLimits"], [0, 1400])
        self.assertEqual(remote["sources"]["SGN_v3"]["segmentation"]["tableData"],
                         {"tsv": {"relativePath": "tables/SGN_v3"}})
        spots = remote["sources"]["synapse_v3_ihc_v9"]["spots"]
        self.assertEqual(spots["boundingBoxMin"], [6.08, 291.46, 23.94])
        self.assertEqual(spots["boundingBoxMax"], [583.68, 1527.22, 1341.02])
        self.assertEqual(remote["views"]["default"], dict(remote["views"]["PV"], uiSelectionGroup="bookmark"))
        self.assertEqual(os.listdir(self.mobie_project), [])

    def test_check_dataset_reports_each_mismatch(self):
        write_file(self.remote_path("tables", "IHC_v11", "default.tsv"), LABEL_TABLE)
        write_file(self.remote_path("tables", "synapse_v3", "default.tsv"), SPOT_TABLE)
        write_file(self.remote_path("images", "ome-zarr", "SGN.ome.zarr", "s0", ".zarray"), "{}")
        # A table folder without default.tsv is no source table.
        write_file(self.remote_path("tables", "PV_SGN_v2", "subtype_ratio.tsv"), "")
        metadata = dataset_json(["IHC_v11"], "IHC_v11")
        # MoBIE reads the image data from the s3Address, so a wrong relativePath does no harm.
        metadata["sources"]["SGN"] = {"segmentation": {"imageData": {
            "ome.zarr": {"relativePath": "images/ome.zarr/SGN.ome.zarr"},
            "ome.zarr.s3": {"s3Address": f"https://s3.example.org/bucket/{DATASET}/images/ome-zarr/SGN.ome.zarr"}}}}
        metadata["views"]["synapses_v3"] = mobie.default_view("spots", "synapses_v3")
        # A view without sourceDisplays is valid, e.g. a bookmark of a position.
        metadata["views"]["apex"] = {"isExclusive": False, "uiSelectionGroup": "bookmark",
                                     "viewerTransform": {"position": [0.0, 0.0, 0.0]}}

        data = mobie.s3_data(REMOTE, DATASET)

        self.assertEqual(data, {"images/ome-zarr/SGN.ome.zarr", "tables/IHC_v11", "tables/synapse_v3"})
        self.assertEqual(mobie.check_dataset(metadata, DATASET, data), [
            "no source lists the data tables/synapse_v3",
            "the source IHC_v11 lists the missing data images/ome-zarr/IHC_v11.ome.zarr",
            "the view synapses_v3 shows the missing source synapses_v3",
            "the default view shows no image",
        ])

    def test_source_image_path(self):
        relative = {"ome.zarr": {"relativePath": "images/ome-zarr/PV_resized.ome.zarr/"}}
        address = {"ome.zarr.s3": {"s3Address": f"https://s3.example.org/bucket/{DATASET}/images/ome-zarr/PV.ome.zarr"}}

        # The folder can have another name than the source, and the s3Address wins over the relativePath.
        self.assertEqual(mobie.source_image_path({"image": {"imageData": relative}}, DATASET),
                         "images/ome-zarr/PV_resized.ome.zarr")
        self.assertEqual(mobie.source_image_path({"image": {"imageData": dict(relative, **address)}}, DATASET),
                         "images/ome-zarr/PV.ome.zarr")
        self.assertIsNone(mobie.source_image_path({"spots": {"tableData": {"tsv": {"relativePath": "tables/x"}}}},
                                                  DATASET))
        self.assertIsNone(mobie.source_image_path({}, DATASET))

    def test_check_dataset_reports_a_bad_synapse_name(self):
        names = ["synapse_v3_ihc_v11", "CTBP2_synapse_v3", "RibB_synapse", "synapses_v3_IHC_v11", "synapse_v3_IHC_v9"]
        metadata = {"sources": {name: {"spots": {"tableData": {"tsv": {"relativePath": f"tables/{name}"}}}}
                                for name in names}, "views": {}}

        messages = mobie.check_dataset(metadata, DATASET, {f"tables/{name}" for name in names})

        self.assertEqual([message.split()[3] for message in messages], ["synapse_v3_IHC_v9", "synapses_v3_IHC_v11"])


if __name__ == "__main__":
    unittest.main()
