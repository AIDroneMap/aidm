import argparse
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest

from modules import config, context, types
from modules.journal import FILENAME as JOURNAL_FILENAME
from stages.mvstex import ODMMvsTexStage, remove_old_textures
from stages.odm_app import ODMApp, find_earlier_run_outputs


def _touch(path, content=b"data"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)
    return path


def _parse_args(project_path, extra_args=None):
    parser = argparse.ArgumentParser()
    argv = ["--project-path", project_path] + (extra_args or [])
    return config.config(argv, parser=parser)


class _FakePhoto:
    def __init__(self, filename, width=1000, height=1000, band_name="RGB", band_index=0):
        self.filename = filename
        self.width = width
        self.height = height
        self.band_name = band_name
        self.band_index = band_index


class _FakeReconstruction:
    def __init__(self, georeferenced=True, has_gcp=False, multi_camera=None, photos=None):
        self._georeferenced = georeferenced
        self._has_gcp = has_gcp
        self.multi_camera = multi_camera
        self.photos = photos if photos is not None else [_FakePhoto("img_0.jpg")]

    def is_georeferenced(self):
        return self._georeferenced

    def has_gcp(self):
        return self._has_gcp


class TestRemoveOldTextures(unittest.TestCase):
    def setUp(self):
        self._saved_args = config.args
        self._saved_mvstex = context.mvstex_path
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = os.path.join(self.tmp.name, "project")
        os.makedirs(self.project)

    def tearDown(self):
        config.args = self._saved_args
        context.mvstex_path = self._saved_mvstex

    def _write_fake_mvstex(self, record_path, new_count=6, ext=".png"):
        script = os.path.join(self.tmp.name, "fake_texrecon.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(
                "import json, os, sys\n"
                "out_prefix = sys.argv[3]\n"
                "out_dir = os.path.dirname(out_prefix)\n"
                "before = sorted(os.listdir(out_dir))\n"
                "with open(%r, 'a', encoding='utf-8') as rec:\n"
                "    rec.write(json.dumps({'out_dir': out_dir, 'before': before}) + '\\n')\n"
                "for i in range(%d):\n"
                "    with open(out_prefix + '_material%%04d_map_Kd%s' %% i, 'wb') as tf:\n"
                "        tf.write(b'new')\n"
                "with open(out_prefix + '.obj', 'w', encoding='utf-8') as of:\n"
                "    of.write('o mesh\\n')\n"
                "with open(out_prefix + '.mtl', 'w', encoding='utf-8') as mf:\n"
                "    mf.write('\\n'.join('newmtl material%%04d' %% i for i in range(%d)) + '\\n')\n"
                % (record_path, new_count, ext, new_count)
            )
        wrapper = os.path.join(self.tmp.name, "fake_texrecon")
        with open(wrapper, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexec %s %s \"$@\"\n" % (sys.executable, script))
        os.chmod(wrapper, os.stat(wrapper).st_mode | stat.S_IXUSR)
        context.mvstex_path = wrapper

    def test_removes_only_texture_images_before_texrecon_runs(self):
        record_path = os.path.join(self.tmp.name, "record.jsonl")
        self._write_fake_mvstex(record_path, new_count=6, ext=".png")

        tree = types.ODM_Tree(self.project)
        for d in (tree.odm_texturing, tree.odm_25dtexturing):
            for i in range(8):
                _touch(os.path.join(d, "odm_textured_model_geo_material%04d_map_Kd.png" % i))
            _touch(os.path.join(d, "odm_textured_model_geo_material10000_map_Kd.tif"))
            _touch(os.path.join(d, "odm_textured_model_geo_material0000_map_Kd.png.aux.xml"))
            _touch(os.path.join(d, "odm_textured_model_geo.obj"))
            _touch(os.path.join(d, "odm_textured_model_geo.mtl"))
            _touch(os.path.join(d, "odm_textured_model_geo_labeling.vec"))
            _touch(os.path.join(d, "odm_textured_model_geo.conf"))
            _touch(os.path.join(d, "notes.txt"))
            _touch(os.path.join(d, "custom_map_Kd.png"))
            # A directory with a matching name must not be deleted
            os.makedirs(os.path.join(d, "odm_textured_model_geo_material0099_map_Kd.png"))

        args = _parse_args(self.project, ["--rerun", "mvs_texturing"])
        stage = ODMMvsTexStage("mvs_texturing", args)
        stage.process(args, {"tree": tree, "reconstruction": _FakeReconstruction()})

        import json
        with open(record_path, encoding="utf-8") as f:
            runs = [json.loads(line) for line in f]
        self.assertEqual(len(runs), 2)
        for run in runs:
            left_before = [n for n in run["before"] if n.startswith("odm_textured_model_geo_material")]
            # Only the directory survived before texrecon ran
            self.assertEqual(left_before, ["odm_textured_model_geo_material0099_map_Kd.png"])
            self.assertIn("notes.txt", run["before"])
            self.assertIn("custom_map_Kd.png", run["before"])
            self.assertIn("odm_textured_model_geo_labeling.vec", run["before"])

        for d in (tree.odm_texturing, tree.odm_25dtexturing):
            files = sorted(n for n in os.listdir(d) if os.path.isfile(os.path.join(d, n)))
            textures = [n for n in files if "_map_Kd." in n and n.startswith("odm_textured_model_geo_material")]
            self.assertEqual(textures, ["odm_textured_model_geo_material%04d_map_Kd.png" % i for i in range(6)])
            for keep in ("notes.txt", "custom_map_Kd.png", "odm_textured_model_geo_labeling.vec",
                         "odm_textured_model_geo.conf", "odm_textured_model_geo.obj",
                         "odm_textured_model_geo.mtl"):
                self.assertIn(keep, files)

    def test_removes_old_textures_in_multispectral_subdirectories(self):
        record_path = os.path.join(self.tmp.name, "record.jsonl")
        self._write_fake_mvstex(record_path, new_count=2, ext=".tif")

        tree = types.ODM_Tree(self.project)
        for band_dir in (tree.odm_texturing, os.path.join(tree.odm_texturing, "red")):
            _touch(os.path.join(band_dir, "odm_textured_model_geo_material0000_map_Kd.png"))
            _touch(os.path.join(band_dir, "odm_textured_model_geo_material0003_map_Kd.tif"))
        _touch(os.path.join(tree.odm_texturing, "odm_textured_model_geo_labeling.vec"))

        multi_camera = [
            {"name": "Green", "photos": [_FakePhoto("g.tif", band_name="Green", band_index=1)]},
            {"name": "Red", "photos": [_FakePhoto("r.tif", band_name="Red", band_index=2)]},
        ]
        args = _parse_args(self.project, ["--use-3dmesh", "--primary-band", "Green", "--rerun", "mvs_texturing"])
        stage = ODMMvsTexStage("mvs_texturing", args)
        stage.process(args, {"tree": tree, "reconstruction": _FakeReconstruction(multi_camera=multi_camera)})

        for band_dir in (tree.odm_texturing, os.path.join(tree.odm_texturing, "red")):
            textures = sorted(
                n for n in os.listdir(band_dir)
                if n.startswith("odm_textured_model_geo_material") and os.path.isfile(os.path.join(band_dir, n))
            )
            self.assertEqual(textures, [
                "odm_textured_model_geo_material0000_map_Kd.tif",
                "odm_textured_model_geo_material0001_map_Kd.tif",
            ])
        self.assertTrue(os.path.isfile(os.path.join(tree.odm_texturing, "odm_textured_model_geo_labeling.vec")))

    def test_keeps_textures_when_not_rerunning(self):
        tree = types.ODM_Tree(self.project)
        _touch(os.path.join(tree.odm_texturing, "odm_textured_model_geo.obj"))
        _touch(os.path.join(tree.odm_25dtexturing, "odm_textured_model_geo.obj"))
        old_3d = _touch(os.path.join(tree.odm_texturing, "odm_textured_model_geo_material0006_map_Kd.png"))
        old_25d = _touch(os.path.join(tree.odm_25dtexturing, "odm_textured_model_geo_material0006_map_Kd.png"))

        args = _parse_args(self.project)
        stage = ODMMvsTexStage("mvs_texturing", args)
        stage.process(args, {"tree": tree, "reconstruction": _FakeReconstruction()})

        self.assertTrue(os.path.isfile(old_3d))
        self.assertTrue(os.path.isfile(old_25d))

    def test_remove_old_textures_missing_dir(self):
        self.assertEqual(remove_old_textures(os.path.join(self.tmp.name, "missing")), [])


class TestEarlierRunOutputs(unittest.TestCase):
    def setUp(self):
        self._saved_args = config.args
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = os.path.join(self.tmp.name, "project")
        os.makedirs(self.project)
        self.tree = types.ODM_Tree(self.project)

    def tearDown(self):
        config.args = self._saved_args

    def _outputs(self, georeferenced=True, has_gcp=False, large=False, boundary=False):
        out = {
            "tree": self.tree,
            "reconstruction": _FakeReconstruction(georeferenced=georeferenced, has_gcp=has_gcp),
            "large": large,
        }
        if boundary:
            out["boundary"] = {"type": "Polygon", "coordinates": []}
        return out

    def _populate_standard_results(self):
        _touch(os.path.join(self.project, "images", "img_0.jpg"))
        _touch(os.path.join(self.project, "notes.txt"))
        _touch(os.path.join(self.project, "odm_dem", "dsm.tif"))
        _touch(os.path.join(self.project, "odm_dem", "user_dem.tif"))
        _touch(os.path.join(self.project, "odm_orthophoto", "odm_orthophoto.tif"))
        _touch(os.path.join(self.project, "odm_orthophoto", "user_ortho.tif"))
        _touch(os.path.join(self.project, "odm_texturing", "odm_textured_model_geo.obj"))
        _touch(os.path.join(self.project, "odm_texturing_25d", "odm_textured_model_geo.obj"))
        _touch(os.path.join(self.project, "odm_meshing", "odm_mesh.ply"))
        _touch(os.path.join(self.project, "odm_meshing", "odm_25dmesh.ply"))
        _touch(os.path.join(self.project, "odm_georeferencing", "odm_georeferenced_model.laz"))
        _touch(os.path.join(self.project, "odm_report", "report.pdf"))
        _touch(os.path.join(self.project, "odm_report", "stats.json"))
        _touch(os.path.join(self.project, "odm_report", "shots.geojson"))

    def test_ticket_270_dtm_and_tiles_removed(self):
        self._populate_standard_results()
        _touch(os.path.join(self.project, "odm_dem", "dtm.tif"))
        _touch(os.path.join(self.project, "odm_dem", "dtm.preview.tif.aux.xml"))
        _touch(os.path.join(self.project, "dsm_tiles", "19", "1", "2.png"))
        _touch(os.path.join(self.project, "dsm_tiles", "19", "1", "3.png"))
        _touch(os.path.join(self.project, "dtm_tiles", "19", "1", "2.png"))
        _touch(os.path.join(self.project, "orthophoto_tiles", "19", "1", "2.png"))
        _touch(os.path.join(self.project, "orthophoto_tiles", "19", "1", "3.png"))
        _touch(os.path.join(self.project, "opensfm", "stats", "dtm.png"))
        _touch(os.path.join(self.project, "opensfm", "stats", "dtm.png.aux.xml"))

        # Rerunning with --dsm only, without --dtm or --tiles
        args = _parse_args(self.project, ["--dsm"])
        found = find_earlier_run_outputs(args, self._outputs())
        self.assertEqual(found, [
            "odm_dem/dtm.tif",
            "dsm_tiles/",
            "dtm_tiles/",
            "orthophoto_tiles/",
            "odm_dem/dtm.preview.tif.aux.xml",
            "opensfm/stats/dtm.png",
            "opensfm/stats/dtm.png.aux.xml",
        ])
        # Nothing is deleted
        for rel in (
            "odm_dem/dtm.tif",
            "odm_dem/dtm.preview.tif.aux.xml",
            "dsm_tiles/19/1/2.png",
            "dtm_tiles/19/1/2.png",
            "orthophoto_tiles/19/1/2.png",
            "opensfm/stats/dtm.png",
            "opensfm/stats/dtm.png.aux.xml",
        ):
            self.assertTrue(os.path.isfile(os.path.join(self.project, rel)), rel)

    def test_kept_results_and_user_files_not_named(self):
        self._populate_standard_results()
        args = _parse_args(self.project, ["--dsm"])
        self.assertEqual(find_earlier_run_outputs(args, self._outputs()), [])

    def test_empty_dirs_and_user_only_dirs_not_named(self):
        os.makedirs(os.path.join(self.project, "odm_dem"))
        os.makedirs(os.path.join(self.project, "odm_orthophoto"))
        os.makedirs(os.path.join(self.project, "dsm_tiles"))
        os.makedirs(os.path.join(self.project, "3d_tiles"))
        _touch(os.path.join(self.project, "odm_orthophoto", "notes.txt"))
        _touch(os.path.join(self.project, "odm_texturing", "notes.txt"))
        _touch(os.path.join(self.project, "odm_texturing", "odm_textured_model_geo_notes.txt"))
        _touch(os.path.join(self.project, "odm_texturing", "odm_textured_model_geo_material0000_map_Kd.jpg"))
        _touch(os.path.join(self.project, "odm_texturing", "backup", "run1", "odm_textured_model_geo.obj"))
        _touch(os.path.join(self.project, "odm_texturing_25d", "notes.txt"))
        _touch(os.path.join(self.project, "odm_texturing_25d", "odm_textured_model_geo_notes.txt"))
        _touch(os.path.join(self.project, "dsm_tiles", "notes.txt"))
        _touch(os.path.join(self.project, "dsm_tiles", "19", "1", "notes.txt"))
        _touch(os.path.join(self.project, "dsm_tiles", "01", "02", "03.png"))
        _touch(os.path.join(self.project, "dtm_tiles", "notes.txt"))
        _touch(os.path.join(self.project, "dtm_tiles", "\u0661\u0669", "\u0661", "\u0662.png"))
        _touch(os.path.join(self.project, "orthophoto_tiles", "notes.txt"))
        _touch(os.path.join(self.project, "orthophoto_tiles", "19", "1", "notes.png"))
        _touch(os.path.join(self.project, "3d_tiles", "notes.txt"))
        _touch(os.path.join(self.project, "3d_tiles", "model", "notes.txt"))
        _touch(os.path.join(self.project, "3d_tiles", "pointcloud", "notes.txt"))
        _touch(os.path.join(self.project, "3d_tiles", "pointcloud", "entwine", "notes.txt"))
        _touch(os.path.join(self.project, "3d_tiles", "pointcloud", "entwine", "ept-hierarchy", "notes.json"))
        _touch(os.path.join(self.project, "3d_tiles", "pointcloud", "entwine", "ept-data", "survey.laz"))
        _touch(os.path.join(self.project, "opensfm", "undistorted", "openmvs", "notes.txt"))
        _touch(os.path.join(self.project, "opensfm", "undistorted", "openmvs", "depthmaps", "notes.txt"))
        _touch(os.path.join(self.project, "opensfm", "undistorted", "openmvs", "depthmaps", "notes.dmap"))
        os.makedirs(os.path.join(self.project, "opensfm", "undistorted", "openmvs", "scene.mvs"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "notes.txt"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept-data", "notes.txt"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept-data", "survey.laz"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept-data", "0-0-0-0.las"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept-data", "0-0-0-0.bin"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept-data", "0-0-0-0.zst"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept-hierarchy", "notes.txt"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept-hierarchy", "notes.json"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept-sources", "notes.txt"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept-sources", "notes.json"))
        os.makedirs(os.path.join(self.project, "entwine_pointcloud", "ept.json"))
        _touch(os.path.join(self.project, "opensfm", "stats", "codem", "notes.txt"))
        _touch(os.path.join(self.project, "opensfm", "stats", "codem", "notes.json"))
        os.makedirs(os.path.join(self.project, "opensfm", "stats", "codem", "registration.json"))

        args = _parse_args(self.project, ["--skip-orthophoto", "--skip-3dmodel", "--fast-orthophoto"])
        self.assertEqual(find_earlier_run_outputs(args, self._outputs()), [])
        args_use3d = _parse_args(self.project, ["--use-3dmesh"])
        self.assertEqual(find_earlier_run_outputs(args_use3d, self._outputs()), [])

    def test_folder_predicates_match_engine_artifacts(self):
        cases = (
            ("3d_tiles/model/tileset.json", "3d_tiles/"),
            ("3d_tiles/pointcloud/tileset.json", "3d_tiles/"),
            ("3d_tiles/pointcloud/entwine/ept.json", "3d_tiles/"),
            ("opensfm/undistorted/openmvs/scene_0000_dense_dense_filtered.ply", "opensfm/undistorted/openmvs/"),
            ("opensfm/undistorted/openmvs/depthmaps/depth0000.dmap", "opensfm/undistorted/openmvs/"),
            ("opensfm/undistorted/openmvs/depthmaps/depth0000.geo.dmap", "opensfm/undistorted/openmvs/"),
            ("opensfm/undistorted/openmvs/depthmaps/depth0000.filtered.dmap", "opensfm/undistorted/openmvs/"),
            ("opensfm/undistorted/openmvs/depthmaps/depth0000.filtered.cmap", "opensfm/undistorted/openmvs/"),
            ("entwine_pointcloud/ept-data/0-0-0-0.laz", "entwine_pointcloud/"),
            ("entwine_pointcloud/ept-hierarchy/0-0-0-0.json", "entwine_pointcloud/"),
            ("entwine_pointcloud/ept-sources/manifest.json", "entwine_pointcloud/"),
            ("entwine_pointcloud/ept-sources/odm_georeferenced_model.json", "entwine_pointcloud/"),
            ("opensfm/stats/codem/registration.json", "opensfm/stats/codem/"),
        )
        for rel, expected in cases:
            with self.subTest(rel=rel):
                project = os.path.join(self.tmp.name, "case_" + rel.replace("/", "_").replace(".", "_"))
                tree = types.ODM_Tree(project)
                _touch(os.path.join(project, rel))
                args = _parse_args(project, ["--dsm", "--fast-orthophoto"])
                outputs = {
                    "tree": tree,
                    "reconstruction": _FakeReconstruction(georeferenced=True, has_gcp=False),
                    "large": False,
                }
                self.assertEqual(find_earlier_run_outputs(args, outputs), [expected])

        texturing_cases = (
            ("odm_texturing/odm_textured_model_geo.obj", "odm_texturing/", ["--skip-3dmodel"]),
            ("odm_texturing/odm_textured_model_geo_material0000_map_Kd.tif", "odm_texturing/", ["--skip-3dmodel"]),
            ("odm_texturing/red/odm_textured_model_geo.obj", "odm_texturing/", ["--skip-3dmodel"]),
            ("odm_texturing_25d/odm_textured_model_geo_labeling.vec", "odm_texturing_25d/", ["--use-3dmesh"]),
        )
        for rel, expected, flags in texturing_cases:
            with self.subTest(rel=rel):
                project = os.path.join(self.tmp.name, "case_" + rel.replace("/", "_").replace(".", "_"))
                tree = types.ODM_Tree(project)
                _touch(os.path.join(project, rel))
                args = _parse_args(project, flags)
                outputs = {
                    "tree": tree,
                    "reconstruction": _FakeReconstruction(georeferenced=True, has_gcp=False),
                    "large": False,
                }
                self.assertEqual(find_earlier_run_outputs(args, outputs), [expected])

    def test_skip_options_name_folders_once(self):
        self._populate_standard_results()
        _touch(os.path.join(self.project, "odm_texturing", "odm_textured_model_geo.glb"))
        _touch(os.path.join(self.project, "odm_texturing", "odm_textured_model_geo_material0000_map_Kd.png"))
        _touch(os.path.join(self.project, "odm_orthophoto", "odm_orthophoto.png"))
        _touch(os.path.join(self.project, "odm_orthophoto", "odm_orthophoto.kmz"))
        _touch(os.path.join(self.project, "odm_orthophoto", "cutline.gpkg"))
        _touch(os.path.join(self.project, "orthophoto_tiles", "19", "0", "0.png"))
        _touch(os.path.join(self.project, "opensfm", "stats", "dsm.png"))

        args = _parse_args(self.project, ["--skip-3dmodel", "--skip-orthophoto", "--skip-report"])
        found = find_earlier_run_outputs(args, self._outputs())
        self.assertEqual(found, [
            "odm_meshing/odm_mesh.ply",
            "odm_texturing/",
            "odm_dem/dsm.tif",
            "odm_orthophoto/",
            "orthophoto_tiles/",
            "odm_report/report.pdf",
            "odm_report/stats.json",
            "opensfm/stats/dsm.png",
        ])

    def test_dtm_with_euclidean_map_expects_dsm_and_maps(self):
        _touch(os.path.join(self.project, "odm_dem", "dsm.tif"))
        _touch(os.path.join(self.project, "odm_dem", "dsm.euclideand.tif"))
        _touch(os.path.join(self.project, "odm_dem", "dtm.tif"))
        _touch(os.path.join(self.project, "odm_dem", "dtm.euclideand.tif"))
        _touch(os.path.join(self.project, "opensfm", "stats", "dsm.png"))
        _touch(os.path.join(self.project, "opensfm", "stats", "dtm.png"))

        args = _parse_args(self.project, ["--dtm", "--dem-euclidean-map"])
        found = find_earlier_run_outputs(args, self._outputs())
        # odm_dem makes dsm.tif for the euclidean map, while odm_report only makes dsm.png for --dsm
        self.assertEqual(found, ["opensfm/stats/dsm.png"])

        args_plain = _parse_args(self.project, ["--dtm"])
        found_plain = find_earlier_run_outputs(args_plain, self._outputs())
        self.assertEqual(found_plain, [
            "odm_dem/dsm.tif",
            "odm_dem/dsm.euclideand.tif",
            "odm_dem/dtm.euclideand.tif",
            "opensfm/stats/dsm.png",
        ])

    def test_crop_and_optimize_disk_space(self):
        _touch(os.path.join(self.project, "odm_dem", "dsm.tif"))
        _touch(os.path.join(self.project, "odm_dem", "dsm.original.tif"))
        _touch(os.path.join(self.project, "odm_orthophoto", "odm_orthophoto.tif"))
        _touch(os.path.join(self.project, "odm_orthophoto", "odm_orthophoto.original.tif"))
        _touch(os.path.join(self.project, "odm_georeferencing", "odm_georeferenced_model.bounds.gpkg"))
        _touch(os.path.join(self.project, "odm_georeferencing", "odm_georeferenced_model.bounds.geojson"))

        args_crop = _parse_args(self.project, ["--dsm", "--crop", "3"])
        self.assertEqual(find_earlier_run_outputs(args_crop, self._outputs()), [])

        args_no_crop = _parse_args(self.project, ["--dsm", "--crop", "0"])
        self.assertEqual(find_earlier_run_outputs(args_no_crop, self._outputs()), [
            "odm_georeferencing/odm_georeferenced_model.bounds.gpkg",
            "odm_georeferencing/odm_georeferenced_model.bounds.geojson",
            "odm_dem/dsm.original.tif",
            "odm_orthophoto/odm_orthophoto.original.tif",
        ])

        args_auto_boundary = _parse_args(self.project, ["--dsm", "--crop", "0", "--auto-boundary"])
        self.assertEqual(find_earlier_run_outputs(args_auto_boundary, self._outputs()), [
            "odm_dem/dsm.original.tif",
            "odm_orthophoto/odm_orthophoto.original.tif",
        ])

        args_opt = _parse_args(self.project, ["--dsm", "--crop", "3", "--optimize-disk-space"])
        self.assertEqual(find_earlier_run_outputs(args_opt, self._outputs()), [
            "odm_dem/dsm.original.tif",
            "odm_orthophoto/odm_orthophoto.original.tif",
        ])

    def test_optional_point_cloud_gltf_3d_tiles_and_ortho_extras(self):
        self._populate_standard_results()
        _touch(os.path.join(self.project, "odm_texturing", "odm_textured_model_geo.glb"))
        _touch(os.path.join(self.project, "odm_texturing_25d", "odm_textured_model_geo.glb"))
        _touch(os.path.join(self.project, "odm_georeferencing", "pc_classify_done.txt"))
        _touch(os.path.join(self.project, "odm_georeferencing", "odm_georeferenced_model.csv"))
        _touch(os.path.join(self.project, "odm_georeferencing", "odm_georeferenced_model.las"))
        _touch(os.path.join(self.project, "odm_georeferencing", "odm_georeferenced_model.copc.laz"))
        _touch(os.path.join(self.project, "entwine_pointcloud", "ept.json"))
        _touch(os.path.join(self.project, "odm_orthophoto", "odm_orthophoto.png"))
        _touch(os.path.join(self.project, "odm_orthophoto", "odm_orthophoto.kmz"))
        _touch(os.path.join(self.project, "odm_orthophoto", "cutline.gpkg"))
        _touch(os.path.join(self.project, "odm_orthophoto", "odm_orthophoto_cut.tif"))
        _touch(os.path.join(self.project, "odm_orthophoto", "odm_orthophoto_feathered.tif"))
        _touch(os.path.join(self.project, "3d_tiles", "model", "tileset.json"))
        _touch(os.path.join(self.project, "odm_georeferencing", "alignment_matrix.json"))
        _touch(os.path.join(self.project, "opensfm", "stats", "codem", "registration.json"))
        _touch(os.path.join(self.project, "opensfm", "undistorted", "openmvs", "scene.mvs"))

        args = _parse_args(self.project, ["--dsm"])
        self.assertEqual(find_earlier_run_outputs(args, self._outputs()), [
            "odm_texturing/odm_textured_model_geo.glb",
            "odm_texturing_25d/odm_textured_model_geo.glb",
            "odm_georeferencing/pc_classify_done.txt",
            "odm_georeferencing/odm_georeferenced_model.csv",
            "odm_georeferencing/odm_georeferenced_model.las",
            "entwine_pointcloud/",
            "odm_georeferencing/odm_georeferenced_model.copc.laz",
            "odm_georeferencing/alignment_matrix.json",
            "opensfm/stats/codem/",
            "odm_orthophoto/odm_orthophoto.png",
            "odm_orthophoto/odm_orthophoto.kmz",
            "odm_orthophoto/cutline.gpkg",
            "odm_orthophoto/odm_orthophoto_cut.tif",
            "odm_orthophoto/odm_orthophoto_feathered.tif",
            "3d_tiles/",
        ])

        args_gltf = _parse_args(self.project, ["--dsm", "--gltf"])
        found_gltf = find_earlier_run_outputs(args_gltf, self._outputs())
        self.assertNotIn("odm_texturing/odm_textured_model_geo.glb", found_gltf)
        self.assertIn("odm_texturing_25d/odm_textured_model_geo.glb", found_gltf)

        args_fast = _parse_args(self.project, ["--dsm", "--fast-orthophoto"])
        self.assertIn("opensfm/undistorted/openmvs/", find_earlier_run_outputs(args_fast, self._outputs()))

    def test_gcp_and_use_exif(self):
        _touch(os.path.join(self.project, "odm_georeferencing", "gcp_list_utm.txt"))
        _touch(os.path.join(self.project, "odm_georeferencing", "ground_control_points.gpkg"))
        _touch(os.path.join(self.project, "odm_georeferencing", "ground_control_points.geojson"))

        args = _parse_args(self.project, ["--use-exif"])
        self.assertEqual(find_earlier_run_outputs(args, self._outputs(has_gcp=False)), [
            "odm_georeferencing/gcp_list_utm.txt",
            "odm_georeferencing/ground_control_points.gpkg",
            "odm_georeferencing/ground_control_points.geojson",
        ])
        self.assertEqual(find_earlier_run_outputs(args, self._outputs(has_gcp=True)), [])

    def test_use_3dmesh_names_25d_folder_and_mesh(self):
        self._populate_standard_results()
        args = _parse_args(self.project, ["--dsm", "--use-3dmesh"])
        self.assertEqual(find_earlier_run_outputs(args, self._outputs()), [
            "odm_meshing/odm_25dmesh.ply",
            "odm_texturing_25d/",
        ])

    def test_split_merge_respects_merge_option(self):
        self._populate_standard_results()
        _touch(os.path.join(self.project, "odm_dem", "dtm.tif"))

        args_dem = _parse_args(self.project, ["--dsm", "--merge", "dem"])
        found = find_earlier_run_outputs(args_dem, self._outputs(large=True))
        self.assertEqual(found, [
            "odm_meshing/odm_mesh.ply",
            "odm_meshing/odm_25dmesh.ply",
            "odm_texturing/",
            "odm_texturing_25d/",
            "odm_georeferencing/odm_georeferenced_model.laz",
            "odm_dem/dtm.tif",
            "odm_orthophoto/",
            "odm_report/report.pdf",
            "odm_report/stats.json",
        ])

    def test_new_project_folder_logs_nothing_and_rerun_warns(self):
        _touch(os.path.join(self.project, "odm_dem", "dtm.tif"))
        _touch(os.path.join(self.project, "dtm_tiles", "19", "0", "0.png"))
        args = _parse_args(self.project)

        def fake_run(outputs):
            outputs["tree"] = self.tree
            outputs["reconstruction"] = _FakeReconstruction()

        buf_new = io.StringIO()
        with contextlib.redirect_stdout(buf_new):
            app_new = ODMApp(args, had_previous_run=False)
            app_new.first_stage.run = fake_run
            self.assertEqual(app_new.execute(), 0)
        self.assertNotIn("left from an earlier run", buf_new.getvalue())

        buf_rerun = io.StringIO()
        with contextlib.redirect_stdout(buf_rerun):
            app_rerun = ODMApp(args, had_previous_run=True)
            app_rerun.first_stage.run = fake_run
            self.assertEqual(app_rerun.execute(), 0)

        out = buf_rerun.getvalue()
        self.assertIn("odm_dem/dtm.tif is left from an earlier run and was not made with these options.", out)
        self.assertIn("dtm_tiles/ is left from an earlier run and was not made with these options.", out)
        self.assertTrue(os.path.isfile(os.path.join(self.project, "odm_dem", "dtm.tif")))
        self.assertTrue(os.path.isfile(os.path.join(self.project, "dtm_tiles", "19", "0", "0.png")))

    def _warning_messages(self, project_path):
        with open(os.path.join(project_path, "log.json"), encoding="utf-8") as f:
            data = json.load(f)
        return [
            msg["message"]
            for stage in data["stages"]
            for msg in stage["messages"]
            if msg["type"] == "warning"
        ]

    def test_cli_detects_previous_run_from_options_and_journal(self):
        from resume_engine import Engine, make_project

        # First run in a new project folder logs no earlier-run warning
        project = make_project(os.path.join(self.tmp.name, "cli_project"))
        engine = Engine(project)
        self.assertEqual(engine.start("--dtm", "--tiles"), 0)
        self.assertFalse(any("left from an earlier run" in m for m in self._warning_messages(project)))

        # Place leftover files from the earlier --dtm --tiles run
        leftovers = [
            "odm_dem/dtm.tif",
            "odm_dem/dtm.preview.tif.aux.xml",
            "dsm_tiles/19/1/2.png",
            "dtm_tiles/19/1/2.png",
            "orthophoto_tiles/19/1/2.png",
            "opensfm/stats/dtm.png.aux.xml",
        ]
        for rel in leftovers:
            _touch(os.path.join(project, rel))
        _touch(os.path.join(project, "odm_dem", "user_note.txt"))

        # Rerun through run.py with options.json present and --dtm --tiles removed
        self.assertEqual(engine.start("--dsm"), 0)
        warnings = self._warning_messages(project)
        for expected in (
            "odm_dem/dtm.tif",
            "odm_dem/dtm.preview.tif.aux.xml",
            "dsm_tiles/",
            "dtm_tiles/",
            "orthophoto_tiles/",
            "opensfm/stats/dtm.png.aux.xml",
        ):
            self.assertIn(
                "%s is left from an earlier run and was not made with these options." % expected,
                warnings,
            )
        self.assertFalse(any("odm_dem/dsm.tif" in m for m in warnings))
        self.assertFalse(any("user_note.txt" in m for m in warnings))
        for rel in leftovers:
            self.assertTrue(os.path.isfile(os.path.join(project, rel)), rel)

        # Remove options.json and leave an unfinished journal; run.py must still detect the earlier run
        opts_path = os.path.join(project, "options.json")
        with open(opts_path, encoding="utf-8") as f:
            saved_opts = json.load(f)
        os.remove(opts_path)
        journal_state = {
            "options": saved_opts,
            "before": None,
            "finished": config.processopts[:-1],
            "rerun": [],
            "stale": [],
            "stage": "odm_postprocess",
            "steps_of": None,
            "steps": [],
            "split_input": None,
        }
        with open(os.path.join(project, JOURNAL_FILENAME), "w", encoding="utf-8") as f:
            json.dump(journal_state, f)

        self.assertEqual(engine.start("--dsm"), 0)
        journal_warnings = self._warning_messages(project)
        self.assertIn(
            "odm_dem/dtm.tif is left from an earlier run and was not made with these options.",
            journal_warnings,
        )
        self.assertTrue(os.path.isfile(os.path.join(project, "odm_dem", "dtm.tif")))


if __name__ == "__main__":
    unittest.main()
