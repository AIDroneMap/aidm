import json
import math
import os
import shlex
import tempfile
import types
import unittest
from unittest import mock

import numpy as np
from pyproj import CRS, Transformer

from modules import ogctiles
from modules.types import ODM_GeoRef, ODM_Reconstruction


class OgctilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def make_tree(self):
        texturing = os.path.join(self.root, "odm_texturing")
        os.makedirs(texturing)
        obj_name = "odm_textured_model_geo.obj"
        input_obj = os.path.join(texturing, obj_name)
        with open(input_obj, "w") as f:
            f.write("# obj\n")

        laz_path = os.path.join(self.root, "odm_georeferenced_model.laz")
        with open(laz_path, "wb") as f:
            f.write(b"laz")

        return types.SimpleNamespace(
            ogc_tiles=os.path.join(self.root, "3d_tiles"),
            opensfm=os.path.join(self.root, "opensfm"),
            odm_georeferencing=os.path.join(self.root, "odm_georeferencing"),
            odm_texturing=texturing,
            odm_25dtexturing=os.path.join(self.root, "odm_25dtexturing"),
            odm_textured_model_obj=obj_name,
            odm_georeferencing_model_laz=laz_path,
        ), input_obj


class TestOgctiles(OgctilesTest):
    def test_missing_tileset_warns_and_removes_partial_model(self):
        _, input_obj = self.make_tree()
        output_path = os.path.join(self.root, "model")
        warnings = []

        def fake_run(cmd):
            os.makedirs(output_path, exist_ok=True)
            with open(os.path.join(output_path, "tile.b3dm"), "wb") as f:
                f.write(b"partial")

        with mock.patch.object(ogctiles.system, "run", side_effect=fake_run), \
                mock.patch.object(ogctiles.log, "WARNING", side_effect=warnings.append):
            ogctiles.build_textured_model(input_obj, output_path)

        self.assertFalse(os.path.exists(output_path))
        self.assertTrue(any(os.path.join(output_path, "tileset.json") in w and "reported no failure" in w for w in warnings), warnings)
        self.assertTrue(any(output_path in w and "Removing" in w for w in warnings), warnings)

    def test_next_start_rebuilds_after_missing_tileset(self):
        tree, _ = self.make_tree()
        args = types.SimpleNamespace(max_concurrency=1)
        model_dir = os.path.join(tree.ogc_tiles, "model")
        tileset_path = os.path.join(model_dir, "tileset.json")
        commands = []
        warnings = []
        obj2tiles_calls = 0

        def fake_run(cmd):
            nonlocal obj2tiles_calls
            commands.append(cmd)
            if cmd.startswith("Obj2Tiles "):
                obj2tiles_calls += 1
                os.makedirs(model_dir, exist_ok=True)
                with open(os.path.join(model_dir, "tile.b3dm"), "wb") as f:
                    f.write(b"tile")
                if obj2tiles_calls >= 2:
                    with open(tileset_path, "w") as f:
                        f.write("{}")

        with mock.patch.object(ogctiles.system, "run", side_effect=fake_run), \
                mock.patch.object(ogctiles.log, "WARNING", side_effect=warnings.append):
            ogctiles.build_3dtiles(args, tree, ODM_Reconstruction([]), rerun=False)
            self.assertFalse(os.path.exists(model_dir))
            self.assertTrue(any(cmd.startswith("entwine ") for cmd in commands), commands)
            self.assertTrue(any("tileset.json" in w for w in warnings), warnings)

            warnings.clear()
            ogctiles.build_3dtiles(args, tree, ODM_Reconstruction([]), rerun=False)
            self.assertEqual(obj2tiles_calls, 2)
            self.assertTrue(os.path.isfile(tileset_path))
            self.assertFalse(any("tileset.json" in w or "Removing" in w for w in warnings), warnings)

            warnings.clear()
            ogctiles.build_3dtiles(args, tree, ODM_Reconstruction([]), rerun=False)
            self.assertEqual(obj2tiles_calls, 2)
            self.assertTrue(os.path.isfile(tileset_path))
            pointcloud_dir = os.path.join(tree.ogc_tiles, "pointcloud")
            self.assertEqual(warnings, ["OGC 3D Tiles model %s already generated" % model_dir,
                                        "OGC 3D Tiles point cloud %s already generated" % pointcloud_dir])

    def test_split_job_says_that_it_has_no_model_tiles(self):
        tree, input_obj = self.make_tree()
        os.remove(input_obj)
        args = types.SimpleNamespace(max_concurrency=1)
        with mock.patch.object(ogctiles.system, "run") as run, \
                mock.patch.object(ogctiles.log, "WARNING") as warning:
            ogctiles.build_3dtiles(args, tree, ODM_Reconstruction([]), split=True)
        self.assertTrue(any(call.args[0].startswith("entwine ") for call in run.call_args_list))
        warning.assert_called_once()
        self.assertIn("no tiles of the 3D model in a split job", warning.call_args.args[0])

    def test_existing_partial_model_dir_is_rebuilt(self):
        tree, _ = self.make_tree()
        args = types.SimpleNamespace(max_concurrency=1)
        model_dir = os.path.join(tree.ogc_tiles, "model")
        tileset_path = os.path.join(model_dir, "tileset.json")
        stale_tile = os.path.join(model_dir, "stale.b3dm")
        os.makedirs(model_dir)
        with open(stale_tile, "wb") as f:
            f.write(b"stale")

        saw_clean_dir = False
        obj2tiles_calls = 0

        def fake_run(cmd):
            nonlocal saw_clean_dir, obj2tiles_calls
            if cmd.startswith("Obj2Tiles "):
                obj2tiles_calls += 1
                saw_clean_dir = not os.path.exists(model_dir)
                os.makedirs(model_dir, exist_ok=True)
                with open(tileset_path, "w") as f:
                    f.write("{}")

        with mock.patch.object(ogctiles.system, "run", side_effect=fake_run), \
                mock.patch.object(ogctiles.log, "WARNING"):
            ogctiles.build_3dtiles(args, tree, ODM_Reconstruction([]), rerun=False)

        self.assertEqual(obj2tiles_calls, 1)
        self.assertTrue(saw_clean_dir)
        self.assertFalse(os.path.exists(stale_tile))
        self.assertTrue(os.path.isfile(tileset_path))

    def test_existing_partial_model_dir_removal_error_continues_to_pointcloud(self):
        tree, _ = self.make_tree()
        args = types.SimpleNamespace(max_concurrency=1)
        model_dir = os.path.join(tree.ogc_tiles, "model")
        os.makedirs(model_dir)
        with open(os.path.join(model_dir, "stale.b3dm"), "wb") as f:
            f.write(b"stale")

        commands = []
        warnings = []

        with mock.patch.object(ogctiles.shutil, "rmtree", side_effect=PermissionError("permission denied")), \
                mock.patch.object(ogctiles.system, "run", side_effect=commands.append), \
                mock.patch.object(ogctiles.log, "WARNING", side_effect=warnings.append):
            ogctiles.build_3dtiles(args, tree, ODM_Reconstruction([]), rerun=False)

        self.assertFalse(any(cmd.startswith("Obj2Tiles ") for cmd in commands), commands)
        self.assertTrue(any(cmd.startswith("entwine ") for cmd in commands), commands)
        self.assertTrue(any(model_dir in w and "permission denied" in w for w in warnings), warnings)

    def test_valid_tileset_is_kept_without_warning(self):
        _, input_obj = self.make_tree()
        output_path = os.path.join(self.root, "model")
        tileset_path = os.path.join(output_path, "tileset.json")
        tile_path = os.path.join(output_path, "tile.b3dm")
        warnings = []

        def fake_run(cmd):
            os.makedirs(output_path, exist_ok=True)
            with open(tile_path, "wb") as f:
                f.write(b"tile")
            with open(tileset_path, "w") as f:
                f.write("{}")

        with mock.patch.object(ogctiles.system, "run", side_effect=fake_run), \
                mock.patch.object(ogctiles.log, "WARNING", side_effect=warnings.append):
            ogctiles.build_textured_model(input_obj, output_path)

        self.assertTrue(os.path.isfile(tileset_path))
        self.assertTrue(os.path.isfile(tile_path))
        self.assertEqual(warnings, [])

    def test_missing_tileset_without_output_dir_warns_without_removal_message(self):
        _, input_obj = self.make_tree()
        output_path = os.path.join(self.root, "model")
        warnings = []

        with mock.patch.object(ogctiles.system, "run"), \
                mock.patch.object(ogctiles.log, "WARNING", side_effect=warnings.append):
            ogctiles.build_textured_model(input_obj, output_path)

        self.assertFalse(os.path.exists(output_path))
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("tileset.json", warnings[0])

    def test_obj2tiles_error_removes_partial_model(self):
        _, input_obj = self.make_tree()
        output_path = os.path.join(self.root, "model")
        warnings = []

        def fake_run(cmd):
            os.makedirs(output_path, exist_ok=True)
            with open(os.path.join(output_path, "tile.b3dm"), "wb") as f:
                f.write(b"partial")
            raise RuntimeError("Obj2Tiles failed")

        with mock.patch.object(ogctiles.system, "run", side_effect=fake_run), \
                mock.patch.object(ogctiles.log, "WARNING", side_effect=warnings.append):
            ogctiles.build_textured_model(input_obj, output_path)

        self.assertFalse(os.path.exists(output_path))
        self.assertIn("Cannot build 3D tiles textured model: Obj2Tiles failed", warnings)
        self.assertFalse(any("reported no failure" in w for w in warnings), warnings)


def obj2tiles_transform(lat, lon):
    """The transform that Obj2Tiles -t writes: its axes are east, down and north, in ECEF"""
    a, b = math.radians(lat), math.radians(lon)
    east = [-math.sin(b), math.cos(b), 0.0]
    north = [-math.sin(a) * math.cos(b), -math.sin(a) * math.sin(b), math.cos(a)]
    up = [math.cos(a) * math.cos(b), math.cos(a) * math.sin(b), math.sin(a)]
    origin = Transformer.from_crs(4979, 4978, always_xy=True).transform(lon, lat, 0.0)
    return east + [0.0] + [-v for v in up] + [0.0] + north + [0.0] + list(origin) + [1.0]


class TestTrueNorth(OgctilesTest):
    """The model tiles of a job with a map projection"""

    def build(self, epsg=32632, lon=11.9, lat=45.4, georeferenced=True, tileset=None):
        """
        Make the tiles of a job whose reference point is near lon, lat
        :param tileset (str) what Obj2Tiles writes, None for the real form
        """
        tree, _ = self.make_tree()
        reconstruction = ODM_Reconstruction([])
        self.offset = [round(v) for v in Transformer.from_crs(4326, epsg, always_xy=True).transform(lon, lat)]
        lon, lat = Transformer.from_crs(epsg, 4326, always_xy=True).transform(*self.offset)
        if georeferenced:
            reconstruction.georef = ODM_GeoRef(CRS.from_epsg(epsg), *self.offset)
            os.makedirs(tree.opensfm)
            with open(os.path.join(tree.opensfm, "reference_lla.json"), "w") as f:
                json.dump({"latitude": lat, "longitude": lon, "altitude": 0.0}, f)

        self.model_dir = os.path.join(tree.ogc_tiles, "model")
        self.tileset_path = os.path.join(self.model_dir, "tileset.json")
        self.warnings = []

        def fake_run(cmd):
            if not cmd.startswith("Obj2Tiles "):
                return
            args = shlex.split(cmd)
            os.makedirs(self.model_dir)
            with open(os.path.join(self.model_dir, "root.b3dm"), "wb") as f:
                f.write(b"tile")
            self.written = tileset
            if tileset is None:
                self.written = json.dumps({
                    "asset": {"version": "1.0"}, "geometricError": 1.5,
                    "root": {"transform": obj2tiles_transform(float(args[args.index("--lat") + 1]),
                                                              float(args[args.index("--lon") + 1])),
                             "boundingVolume": {"box": [0.0] * 12},
                             "content": {"uri": "root.b3dm"},
                             "children": [{"content": {"uri": "LOD-0/Mesh.b3dm"}}]}}, indent=1)
            with open(self.tileset_path, "w") as f:
                f.write(self.written)

        with mock.patch.object(ogctiles.system, "run", side_effect=fake_run), \
                mock.patch.object(ogctiles.log, "WARNING", side_effect=self.warnings.append):
            ogctiles.build_3dtiles(types.SimpleNamespace(max_concurrency=1), tree, reconstruction)

    def read_tileset(self):
        with open(self.tileset_path) as f:
            return f.read()

    def assertKept(self):
        """The tiles are there as Obj2Tiles wrote them"""
        self.assertEqual(self.read_tileset(), self.written)
        self.assertTrue(os.path.isfile(os.path.join(self.model_dir, "root.b3dm")))

    def test_points_lie_at_their_map_position(self):
        points = np.array([(100, 0, 0), (0, 100, 0), (-70, 70, 20)], dtype=float)
        for name, epsg, lon, lat in (("east of the central meridian", 32632, 11.9, 45.4),
                                     ("west of the central meridian", 32632, 6.2, 45.4),
                                     ("east, southern hemisphere", 32723, -43.2, -23.5),
                                     ("west, southern hemisphere", 32723, -46.6, -23.5),
                                     ("Lambert 93", 2154, -4.5, 48.4)):
            with self.subTest(name):
                self.setUp()
                self.build(epsg, lon, lat)
                x, y, z = points.T
                map_lon, map_lat = Transformer.from_crs(epsg, 4326, always_xy=True).transform(
                    self.offset[0] + x, self.offset[1] + y)
                expected = np.column_stack(
                    Transformer.from_crs(4979, 4978, always_xy=True).transform(map_lon, map_lat, z))

                def place(tileset):
                    # A viewer turns the Y axis of glTF up before it applies the transform
                    matrix = np.array(tileset["root"]["transform"]).reshape(4, 4).T
                    placed = matrix @ np.array([x, -z, y, np.ones(len(x))])
                    return np.linalg.norm(placed[:3].T - expected, axis=1).max()

                turned, written = json.loads(self.read_tileset()), json.loads(self.written)
                # The map scale moves a point by up to 0.1 m in 100 m, the angle by more than 1 m
                self.assertLess(place(turned), 0.1)
                self.assertGreater(place(written), 1)
                del turned["root"]["transform"], written["root"]["transform"]
                self.assertEqual(turned, written)
                self.assertEqual(os.listdir(self.model_dir).count("tileset.json.tmp"), 0)
                self.assertEqual(self.warnings, [])

    def test_central_meridian_keeps_the_file(self):
        for lat in (45.4, -23.5):
            with self.subTest(lat):
                self.setUp()
                self.build(32632 if lat > 0 else 32732, 9.0, lat)
                self.assertKept()
                self.assertEqual(self.warnings, [])

    def test_job_without_georeferencing_keeps_the_file(self):
        self.build(georeferenced=False)
        self.assertKept()
        self.assertEqual(self.warnings, [])

    def test_unreadable_transform_warns_and_keeps_the_tiles(self):
        for tileset in ('{"root": {', "[]", "{}", '{"root": {}}', '{"root": {"transform": null}}',
                        '{"root": {"transform": [1, 0, 0]}}', '{"root": {"transform": "%s"}}' % ("a" * 16),
                        '{"root": {"transform": [%s]}}' % ", ".join(["NaN"] * 16)):
            with self.subTest(tileset):
                self.setUp()
                self.build(tileset=tileset)
                self.assertKept()
                self.assertEqual(len(self.warnings), 1, self.warnings)
                self.assertIn("true north", self.warnings[0])

    def test_failed_write_warns_and_keeps_the_tiles(self):
        with mock.patch("modules.journal.os.fsync", side_effect=OSError("No space left on device")):
            self.build()
        self.assertKept()
        self.assertEqual(len(self.warnings), 1, self.warnings)
        self.assertIn("No space left on device", self.warnings[0])


if __name__ == "__main__":
    unittest.main()
