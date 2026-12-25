import os
import tempfile
import unittest
from unittest import mock

from modules import config
from modules import system
from modules import types
from modules.dem import commands
from stages import openmvs


class _StopAfterTileList(Exception):
    pass


class TestProjectFolderGlobs(unittest.TestCase):
    def setUp(self):
        self._saved_args = config.args
        self.addCleanup(setattr, config, "args", self._saved_args)

    def test_create_dem_finds_only_own_tiles_with_brackets(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        bracket_dir = os.path.join(tmp.name, "Vigna [2]")
        neighbour_dir = os.path.join(tmp.name, "Vigna 2")
        os.makedirs(bracket_dir)
        os.makedirs(neighbour_dir)

        own_tile = os.path.join(bracket_dir, "r0.5_x0_y0.tif")
        other_tile = os.path.join(neighbour_dir, "r0.5_x1_y1.tif")
        open(own_tile, "w").close()
        open(other_tile, "w").close()

        recorded_tiles = []

        def fake_run(cmd, **kwargs):
            if cmd.startswith("renderdem "):
                return
            if cmd.startswith("gdalbuildvrt "):
                with open(os.path.join(bracket_dir, "tiles_list.txt"), encoding="utf-8") as f:
                    recorded_tiles.extend(line.strip() for line in f if line.strip())
                raise _StopAfterTileList()
            raise AssertionError("Unexpected command: %s" % cmd)

        with mock.patch.object(commands.system, "run", side_effect=fake_run), \
                mock.patch.object(commands, "run", side_effect=fake_run):
            with self.assertRaises(_StopAfterTileList):
                commands.create_dem("cloud.laz", "dsm", outdir=bracket_dir)

        self.assertEqual(recorded_tiles, [os.path.abspath(own_tile)])

    def test_openmvs_finds_only_own_subscenes_with_brackets(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        project = os.path.join(tmp.name, "Vigna [2]")
        neighbour = os.path.join(tmp.name, "Vigna 2")
        own_mvs = os.path.join(project, "opensfm", "undistorted", "openmvs")
        other_mvs = os.path.join(neighbour, "opensfm", "undistorted", "openmvs")
        os.makedirs(own_mvs)
        os.makedirs(other_mvs)

        open(os.path.join(own_mvs, "scene.mvs"), "w").close()
        own_scene = os.path.join(own_mvs, "scene_0001.mvs")
        other_scene = os.path.join(other_mvs, "scene_0002.mvs")
        open(own_scene, "w").close()
        open(other_scene, "w").close()

        args = config.config(["--project-path", project, "--no-gpu", "--pc-filter", "0"])
        tree = types.ODM_Tree(project)
        reconstruction = mock.Mock(photos=[mock.Mock(width=1000, height=1000)])
        outputs = {
            "tree": tree,
            "reconstruction": reconstruction,
            "undist_image_max_size": 1000,
        }

        commands_run = []
        with mock.patch.dict(os.environ, {"ODX_LOW_MEMORY": "1"}), \
                mock.patch.object(openmvs.system, "run", side_effect=lambda cmd, **kw: commands_run.append(cmd)):
            with self.assertRaises(system.ExitException) as raised:
                openmvs.ODMOpenMVSStage("openmvs", args).process(args, outputs)

        self.assertNotIn("No OpenMVS scenes found", str(raised.exception))
        self.assertTrue(any(own_scene in cmd for cmd in commands_run), commands_run)
        self.assertFalse(any(other_scene in cmd for cmd in commands_run), commands_run)


if __name__ == "__main__":
    unittest.main()
