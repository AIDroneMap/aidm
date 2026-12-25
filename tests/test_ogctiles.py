import os
import tempfile
import types
import unittest
from unittest import mock

from modules import ogctiles


class TestOgctiles(unittest.TestCase):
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
            ogctiles.build_3dtiles(args, tree, None, rerun=False)
            self.assertFalse(os.path.exists(model_dir))
            self.assertTrue(any(cmd.startswith("entwine ") for cmd in commands), commands)
            self.assertTrue(any("tileset.json" in w for w in warnings), warnings)

            warnings.clear()
            ogctiles.build_3dtiles(args, tree, None, rerun=False)
            self.assertEqual(obj2tiles_calls, 2)
            self.assertTrue(os.path.isfile(tileset_path))
            self.assertFalse(any("tileset.json" in w or "Removing" in w for w in warnings), warnings)

            warnings.clear()
            ogctiles.build_3dtiles(args, tree, None, rerun=False)
            self.assertEqual(obj2tiles_calls, 2)
            self.assertTrue(os.path.isfile(tileset_path))
            pointcloud_dir = os.path.join(tree.ogc_tiles, "pointcloud")
            self.assertEqual(warnings, ["OGC 3D Tiles model %s already generated" % model_dir,
                                        "OGC 3D Tiles point cloud %s already generated" % pointcloud_dir])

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
            ogctiles.build_3dtiles(args, tree, None, rerun=False)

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
            ogctiles.build_3dtiles(args, tree, None, rerun=False)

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


if __name__ == "__main__":
    unittest.main()
