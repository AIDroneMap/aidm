import os
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np

from modules import config
from modules import context
from modules import system
from modules import types
from modules.point_cloud import ply_info
from stages import openmvs

GROUND = 300.0  # Height of the ground of the synthetic survey, in meters


def write_ply(path, count):
    with open(path, "wb") as f:
        f.write(("ply\nformat binary_little_endian 1.0\nelement vertex %s\nproperty float x\nend_header\n" % count).encode())
        f.write(np.arange(count, dtype="<f4").tobytes())


class FakeDensify:
    """
    Stands in for DensifyPointCloud, called through system.run.
    :param subscenes for each sub-scene, its number of points after the fusion and after the filter
    :param full_run_code exit code of a dense step that also fuses the depth maps
    """
    def __init__(self, folder, subscenes=(), full_run_code=0):
        self.folder = folder
        self.subscenes = subscenes
        self.full_run_code = full_run_code
        self.commands = []

    def __call__(self, cmd, **kwargs):
        self.commands.append(cmd)
        if "--sub-scene-area" in cmd:
            for i in range(len(self.subscenes)):
                open(os.path.join(self.folder, "scene_%04d.mvs" % i), "w").close()
        elif "scene_0" in cmd:
            index = int(cmd.split("scene_0")[1][:3])
            fused, filtered = self.subscenes[index]
            name = os.path.join(self.folder, "scene_%04d_dense" % index)
            # Like the program, write no PLY for a cloud without points
            if "--filter-point-cloud" in cmd:
                if filtered:
                    write_ply(name + "_dense_filtered.ply", filtered)
            elif fused:
                write_ply(name + ".ply", fused)
        elif "--filter-point-cloud" in cmd:
            write_ply(os.path.join(self.folder, "scene_dense_dense_filtered.ply"), 5)
        elif "--fusion-mode 1" not in cmd:
            if self.full_run_code:
                raise system.SubprocessException("Child returned %s" % self.full_run_code, self.full_run_code)
            open(os.path.join(self.folder, "scene_dense.mvs"), "w").close()


class TestOpenMVSLowMemory(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, config, "args", config.args)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def project(self, name):
        """Return the openmvs folder of a new project, with a scene file."""
        folder = os.path.join(self.tmp, name, "opensfm", "undistorted", "openmvs")
        os.makedirs(folder)
        open(os.path.join(folder, "scene.mvs"), "w").close()
        return folder

    def run_stage(self, name, low_memory, options=(), size=640):
        """Run the stage on the project and return the path of its point cloud."""
        project = os.path.join(self.tmp, name)
        args = config.config(["--project-path", project, "--no-gpu", *options])
        tree = types.ODM_Tree(project)
        outputs = {
            "tree": tree,
            "reconstruction": mock.Mock(photos=[mock.Mock(width=size, height=size)]),
            "undist_image_max_size": size,
        }
        with mock.patch.dict(os.environ):
            os.environ.pop("ODX_LOW_MEMORY", None)
            if low_memory:
                os.environ["ODX_LOW_MEMORY"] = "1"
            openmvs.ODMOpenMVSStage("openmvs", args).process(args, outputs)
        return tree.openmvs_model

    def run_fake(self, name, low_memory=True, **kwargs):
        fake = FakeDensify(self.project(name), **kwargs)
        with mock.patch.object(openmvs.system, "run", side_effect=fake):
            return self.run_stage(name, low_memory, ["--max-concurrency", "2"]), fake.commands

    def test_subscenes_without_points_are_left_out(self):
        cloud, _ = self.run_fake("some", subscenes=[(10, 7), (0, 0), (10, 0), (10, 4)])
        self.assertEqual(ply_info(cloud)["vertex_count"], 11)

        cloud, _ = self.run_fake("one", subscenes=[(10, 0), (10, 7)])
        self.assertEqual(ply_info(cloud)["vertex_count"], 7)

    def test_no_points_at_all_stops_with_advice(self):
        for name, subscenes in (("fusion", [(0, 0), (0, 0)]), ("filter", [(10, 0)])):
            with self.subTest(name), self.assertRaises(system.ExitException) as raised:
                self.run_fake(name, subscenes=subscenes)
            for advice in ("more memory", "ODX_LOW_MEMORY", "--pc-quality"):
                self.assertIn(advice, str(raised.exception))

    def test_lack_of_memory_leads_to_subscenes(self):
        for code in (137, 143, 3221226505):
            with self.subTest(code):
                cloud, commands = self.run_fake("oom%s" % code, low_memory=False, subscenes=[(10, 7), (10, 4)], full_run_code=code)
                self.assertEqual(ply_info(cloud)["vertex_count"], 11)
                self.assertNotIn("--fusion-mode", commands[0])
                self.assertEqual(commands[1], commands[0].replace(" --cuda-device", " --fusion-mode 1 --cuda-device"))

    def test_normal_run_keeps_its_commands(self):
        _, commands = self.run_fake("normal", low_memory=False)
        folder = os.path.join(self.tmp, "normal", "opensfm", "undistorted", "openmvs")
        self.assertEqual(commands, [
            '"%s" "%s/scene.mvs" --resolution-level 1 --dense-config-file "%s/Densify.ini" --max-resolution 640 '
            '--min-resolution 640 --max-threads 2 --number-views-fuse 2 --sub-resolution-levels 2 --archive-type 3 '
            '-w "%s/depthmaps" -v 0 --cuda-device -2' % (context.omvs_densify_path, folder, folder, folder),
            '"%s" --filter-point-cloud -20 -i "%s/scene_dense.mvs" -v 0 --cuda-device -2' % (context.omvs_densify_path, folder),
        ])

    def write_survey(self, folder, width):
        """
        Write a scene that looks straight down on flat ground far above the
        origin. OpenMVS gives such a scene no region of interest.
        :param width of the photos, in pixels
        """
        from opensfm import pydense

        height, focal, flight_height, scale = width * 3 // 4, width * 0.9375, 100.0, 5.0
        rng = np.random.default_rng(1)
        ground = np.zeros((900, 1200), np.float32)
        for cells in (10, 25, 60):  # Texture of several sizes, scale pixels per meter
            noise = rng.uniform(0, 1, (900 // cells, 1200 // cells)).astype(np.float32)
            ground += cv2.resize(noise, (1200, 900), interpolation=cv2.INTER_CUBIC)
        ground = cv2.normalize(ground, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)

        K = np.array([[focal, 0, (width - 1) / 2], [0, focal, (height - 1) / 2], [0, 0, 1]])
        down = np.diag([1.0, -1.0, -1.0])
        exporter = pydense.OpenMVSExporter()
        exporter.add_camera("camera", K, width, height)
        shots = {}
        for y in (-12.0, 12.0):
            for x in (-20.0, 0.0, 20.0):
                name = "%d_%d.png" % (x, y)
                center = np.array([x, y, GROUND + flight_height])
                # From the ground texture to the photo, through the plane of the ground
                to_ground = np.array([[1 / scale, 0, -120], [0, -1 / scale, 90], [0, 0, 1]])
                pose = np.array([[1, 0, -x], [0, -1, y], [0, 0, flight_height]])
                photo = cv2.warpPerspective(ground, K @ pose @ to_ground, (width, height))
                path = os.path.join(folder, name)
                cv2.imwrite(path, cv2.cvtColor(photo, cv2.COLOR_GRAY2BGR))
                exporter.add_shot(path, "", name, "camera", down, center)
                shots[name] = center

        for x in np.arange(-66, 67, 3.0):
            for y in np.arange(-48, 49, 3.0):
                point = np.array([x, y, GROUND + rng.uniform(-0.2, 0.2)])
                views = [name for name, center in shots.items()
                         if abs(x - center[0]) < 52 and abs(y - center[1]) < 39]
                if len(views) > 1:
                    exporter.add_point(point, views)
        exporter.export(os.path.join(folder, "scene.mvs"))

    def read_points(self, path):
        """Return the positions of the points of a PLY that starts each point with x, y and z as floats."""
        count = ply_info(path)["vertex_count"]
        with open(path, "rb") as f:
            data = f.read()
        body = data[data.index(b"end_header\n") + len(b"end_header\n"):]
        return np.frombuffer(body, np.uint8).reshape(count, -1)[:, :12].copy().view("<f4")

    def test_low_memory_keeps_the_points_of_a_real_scene(self):
        # Runs DensifyPointCloud itself
        for options, width in (([], 320), (["--pc-skip-geometric"], 320), (["--pc-quality", "low"], 640)):
            with self.subTest(options):
                clouds = []
                for low_memory in (False, True):
                    name = "real%s%s" % (len(options), low_memory)
                    self.write_survey(self.project(name), width)
                    clouds.append(self.read_points(self.run_stage(name, low_memory, options, size=width)))

                whole, tiled = clouds
                self.assertGreater(len(whole), 10000)
                self.assertAlmostEqual(len(tiled) / len(whole), 1, delta=0.05)
                self.assertAlmostEqual(np.median(tiled[:, 2]), GROUND, delta=0.5)
                np.testing.assert_allclose(np.percentile(tiled, (1, 99), axis=0), np.percentile(whole, (1, 99), axis=0), atol=2)


if __name__ == "__main__":
    unittest.main()
