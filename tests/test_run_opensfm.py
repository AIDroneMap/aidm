"""
Runs the OpenSfM stage on a small project whose reconstruction already exists,
so that only the steps from the undistortion on do any work.
"""
import glob
import os
import sys
import tempfile
import unittest

import cv2
import numpy as np
import yaml

from modules import config, context, types
from modules.journal import RunJournal
from modules.osfm import OSFMContext
from modules.photo import ODM_Photo
from opensfm import pygeometry, pymap
from opensfm.dataset import DataSet
from opensfm.types import Reconstruction
from stages.run_opensfm import ODMOpenSfMStage

IMAGE_WIDTH = 400
IMAGE_HEIGHT = 200


def panorama_camera(camera_id="pano", width=IMAGE_WIDTH):
    camera = pygeometry.Camera.create_spherical()
    camera.id = camera_id
    camera.width = width
    camera.height = width // 2
    return camera


def perspective_camera(camera_id="flat", width=IMAGE_WIDTH):
    camera = pygeometry.Camera.create_perspective(0.85, 0.0, 0.0)
    camera.id = camera_id
    camera.width = width
    camera.height = width // 2
    return camera


class TestRunOpenSfM(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree = types.ODM_Tree(tmp.name)
        os.makedirs(self.tree.dataset_raw)
        for folder in ("exif", "features", "matches"):
            os.makedirs(self.opensfm(folder))

    def opensfm(self, *paths):
        return os.path.join(self.tree.opensfm, *paths)

    def write_project(self, camera, stopped):
        """
        Write the files of a project with one image, up to its reconstruction.
        :param stopped True for a project whose undistortion failed in an earlier run
        """
        image = np.random.default_rng(0).integers(0, 255, (IMAGE_HEIGHT, IMAGE_WIDTH, 3), dtype=np.uint8)
        image_path = os.path.join(self.tree.dataset_raw, "a.jpg")
        cv2.imwrite(image_path, image)

        settings = {"processes": 1, "undistorted_image_format": "tif"}
        if stopped:
            settings["undistorted_image_max_size"] = IMAGE_WIDTH
            open(self.opensfm("updated_config.txt"), "w").close()
        with open(self.opensfm("config.yaml"), "w") as f:
            yaml.dump(settings, f)
        with open(self.opensfm("image_list.txt"), "w") as f:
            f.write(image_path + "\n")

        reconstruction = Reconstruction()
        reconstruction.add_camera(camera)
        reconstruction.create_shot("a.jpg", camera.id, pygeometry.Pose())
        tracks = pymap.TracksManager()
        tracks.add_observation("a.jpg", "1", pymap.Observation(0.0, 0.0, 0.004, 255, 255, 255, 1))

        data = DataSet(self.tree.opensfm)
        data.save_camera_models({camera.id: camera})
        data.save_reconstruction([reconstruction])
        data.save_tracks_manager(tracks)
        return settings, image_path

    def run_stage(self, image_path):
        args = config.config(["--project-path", self.tree.root_path, "--skip-report"])
        reconstruction = types.ODM_Reconstruction([ODM_Photo(image_path)])
        ODMOpenSfMStage("opensfm", args).process(args, {"tree": self.tree, "reconstruction": reconstruction})

    def read_config(self):
        with open(self.opensfm("config.yaml")) as f:
            return yaml.safe_load(f)

    def assert_panorama_is_cut(self, stopped):
        _, image_path = self.write_project(panorama_camera(), stopped)
        self.run_stage(image_path)

        self.assertEqual(self.read_config()["depthmap_resolution"], IMAGE_WIDTH // 4)
        views = glob.glob(self.opensfm("undistorted", "images", "*.tif"))
        self.assertEqual(len(views), 6)
        for view in views:
            self.assertEqual(cv2.imread(view).shape, (IMAGE_WIDTH // 4, IMAGE_WIDTH // 4, 3))
        self.assertTrue(os.path.isfile(self.tree.opensfm_reconstruction_nvm))

    def test_panorama_is_cut_into_views(self):
        """The camera type alone decides: --camera-lens is not set."""
        self.assert_panorama_is_cut(stopped=False)

    def test_panorama_project_that_stopped_continues(self):
        self.assert_panorama_is_cut(stopped=True)

    def test_finished_stage_is_passed_over(self):
        """
        A run that was stopped in a later stage starts again: the views and
        their width stay, and the next stages get the same size as before.
        """
        _, image_path = self.write_project(panorama_camera(), stopped=False)
        args = config.config(["--project-path", self.tree.root_path, "--skip-report"])
        journal = RunJournal(self.tree.root_path, config.processopts)
        journal.start(args)

        def run():
            stage = ODMOpenSfMStage("opensfm", args)
            stage.journal = journal
            outputs = {"tree": self.tree, "reconstruction": types.ODM_Reconstruction([ODM_Photo(image_path)])}
            stage.run(outputs)
            views = glob.glob(self.opensfm("undistorted", "images", "*.tif"))
            return outputs["undist_image_max_size"], self.read_config(), {v: os.stat(v).st_mtime_ns for v in views}

        first = run()
        self.assertTrue(journal.is_finished("opensfm"))
        self.assertEqual(first[1]["depthmap_resolution"], IMAGE_WIDTH // 4)
        self.assertEqual(len(first[2]), 6)
        self.assertEqual(run(), first)

    def test_finished_undistortion_needs_no_camera_models(self):
        """The golden input is such a project: undistorted, without the camera file."""
        _, image_path = self.write_project(perspective_camera(), stopped=False)
        self.run_stage(image_path)
        os.remove(self.opensfm("camera_models.json"))
        before = self.read_config()

        self.run_stage(image_path)
        self.assertEqual(self.read_config(), before)

    def test_each_undistortion_sets_the_view_width(self):
        """A job with several bands undistorts twice, and can stop between the two."""
        for run_id in ("nominal", "primary"):
            with self.subTest(run_id=run_id):
                self.write_project(panorama_camera(), stopped=True)
                OSFMContext(self.tree.opensfm).convert_and_undistort(IMAGE_WIDTH, runId=run_id)
                self.assertEqual(self.read_config()["depthmap_resolution"], IMAGE_WIDTH // 4)

    def test_convert_and_undistort_drops_non_tiff_and_missing_entries(self):
        import contextlib
        import io
        from PIL import Image

        camera = perspective_camera()
        self.write_project(camera, stopped=True)
        space_dir = self.opensfm(" ", "images")
        os.makedirs(space_dir)
        Image.new("RGB", (64, 48), (10, 20, 30)).save(os.path.join(space_dir, "extra.tif"), format="PNG")
        with open(self.opensfm("image_list.txt"), "a") as f:
            f.write(" /images/extra.tif\n/vsimem/missing.tif\n")

        data = DataSet(self.tree.opensfm)
        recon = data.load_reconstruction()[0]
        recon.create_shot("extra.tif", camera.id, pygeometry.Pose())
        recon.create_shot("missing.tif", camera.id, pygeometry.Pose())
        data.save_reconstruction([recon])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            OSFMContext(self.tree.opensfm).convert_and_undistort(IMAGE_WIDTH)

        output = buf.getvalue()
        self.assertEqual(os.listdir(self.opensfm("undistorted", "images")), ["a.jpg.tif"])
        self.assertIn("extra.tif will not be used: its name ends in .tif, but the file is not a TIFF", output)
        self.assertIn("missing.tif will not be used: it is not a file", output)

    def test_unreadable_image_list_reports_file_name(self):
        import shutil
        from unittest import mock
        from modules import system

        _, image_path = self.write_project(perspective_camera(), stopped=True)
        list_path = self.opensfm("image_list.txt")
        features_keep = self.opensfm("features", "keep.txt")
        matches_keep = self.opensfm("matches", "keep.txt")
        open(features_keep, "w", encoding="utf-8").close()
        open(matches_keep, "w", encoding="utf-8").close()
        shutil.rmtree(self.opensfm("exif"))

        octx = OSFMContext(self.tree.opensfm)
        for payload in (b"\xff\xfe", b"", b"\n  \t\r\n"):
            with self.subTest(payload=payload):
                with open(list_path, "wb") as f:
                    f.write(payload)

                with self.assertRaises(system.ExitException) as ctx:
                    octx.convert_and_undistort(IMAGE_WIDTH)
                self.assertIn("Cannot read saved photo list", str(ctx.exception))
                self.assertIn("image_list.txt", str(ctx.exception))

                if os.path.isdir(self.opensfm("exif")):
                    shutil.rmtree(self.opensfm("exif"))
                with self.assertRaises(system.ExitException) as ctx:
                    octx.photos_to_metadata([ODM_Photo(image_path)], False, 0, 10)
                self.assertIn("Cannot read saved photo list", str(ctx.exception))
                self.assertIn("image_list.txt", str(ctx.exception))

                with self.assertRaises(system.ExitException) as ctx:
                    octx.take_own_features(octx)
                self.assertIn("Cannot read saved photo list", str(ctx.exception))
                self.assertIn("image_list.txt", str(ctx.exception))
                self.assertTrue(os.path.isfile(features_keep))
                self.assertTrue(os.path.isfile(matches_keep))

                if sys.platform != "win32":
                    fake_opensfm = os.path.join(self.tree.root_path, "fake_opensfm")
                    os.makedirs(os.path.join(fake_opensfm, "bin"), exist_ok=True)
                    marker = os.path.join(self.tree.root_path, "opensfm_ran")
                    fake_bin = os.path.join(fake_opensfm, "bin", "opensfm")
                    with open(fake_bin, "w", encoding="utf-8") as f:
                        f.write("#!%s\nopen(%r, 'w').close()\n" % (sys.executable, marker))
                    os.chmod(fake_bin, 0o755)
                    with mock.patch.object(context, "opensfm_path", fake_opensfm):
                        with self.assertRaises(system.ExitException) as ctx:
                            octx.run("detect_features")
                    self.assertIn("Cannot read saved photo list", str(ctx.exception))
                    self.assertIn("image_list.txt", str(ctx.exception))
                    self.assertFalse(os.path.exists(marker))

        with open(list_path, "w", encoding="utf-8") as f:
            f.write(image_path + "\n")
        with self.assertRaises(system.SubprocessException):
            octx.run("unknown_command")

    def test_setup_writes_image_list_as_utf8(self):
        import builtins
        import contextlib
        import io
        from unittest import mock
        from PIL import Image
        from modules.gcp import GCPFile
        from stages.odm_app import _has_invalid_saved_photo

        image_path = os.path.join(self.tree.dataset_raw, "café.jpg")
        Image.new("RGB", (64, 48), (10, 20, 30)).save(image_path, format="JPEG")
        photo = ODM_Photo(image_path)
        args = config.config(["--project-path", self.tree.root_path, "--skip-report"])
        reconstruction = types.ODM_Reconstruction([photo])
        reconstruction.gcp = GCPFile(None)
        octx = OSFMContext(self.tree.opensfm)

        real_open = builtins.open

        def cp1252_default_open(file, mode="r", *args, **kwargs):
            if "b" not in mode and len(args) < 2 and "encoding" not in kwargs:
                kwargs["encoding"] = "cp1252"
            return real_open(file, mode, *args, **kwargs)

        buf = io.StringIO()
        with mock.patch("builtins.open", cp1252_default_open), contextlib.redirect_stdout(buf):
            octx.setup(args, self.tree.dataset_raw, [photo], reconstruction)
            octx._check_image_list()
            invalid = _has_invalid_saved_photo(self.tree.root_path)

        self.assertFalse(invalid)
        self.assertNotIn("Cannot read saved photo list", buf.getvalue())
        with open(self.opensfm("image_list.txt"), "rb") as f:
            self.assertEqual(f.read(), (image_path + "\n").encode("utf-8"))

    def test_run_starts_opensfm_in_utf8_mode_on_windows(self):
        import json
        from unittest import mock
        from modules import system

        self.write_project(perspective_camera(), stopped=True)
        fake_opensfm = os.path.join(self.tree.root_path, "fake_opensfm")
        os.makedirs(os.path.join(fake_opensfm, "bin"), exist_ok=True)
        out_file = os.path.join(self.tree.root_path, "opensfm_call.json")
        fake_main = os.path.join(fake_opensfm, "bin", "opensfm_main.py")
        with open(fake_main, "w", encoding="utf-8") as f:
            f.write(
                "import json, os, sys\n"
                f"with open({out_file!r}, 'w', encoding='utf-8') as out:\n"
                "    json.dump({'utf8_mode': sys.flags.utf8_mode, 'argv': sys.argv[1:], 'gdal_skip': os.environ.get('GDAL_SKIP')}, out)\n"
                "if sys.argv[1] == 'detect_features':\n"
                "    os.makedirs(os.path.join(sys.argv[-1], 'features'), exist_ok=True)\n"
                "    sys.exit(3)\n"
            )

        args = config.config(["--project-path", self.tree.root_path, "--skip-report"])
        journal = RunJournal(self.tree.root_path, config.processopts)
        journal.start(args)
        octx = OSFMContext(self.tree.opensfm, journal)

        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.object(context, "opensfm_path", fake_opensfm):
            octx.run("reconstruct --algorithm incremental")

            with open(out_file, encoding="utf-8") as f:
                recorded = json.load(f)
            self.assertEqual(recorded["utf8_mode"], 1)
            self.assertEqual(recorded["argv"], ["reconstruct", "--algorithm", "incremental", self.tree.opensfm])
            self.assertIsNotNone(recorded["gdal_skip"])

            features_dir = self.opensfm("features")
            os.rmdir(features_dir)
            with self.assertRaises(system.SubprocessException) as ctx:
                octx.feature_matching()

        self.assertEqual(ctx.exception.errorCode, 3)
        self.assertFalse(journal.has_step("features"))
        self.assertTrue(os.path.isdir(features_dir))
        octx.discard_unfinished(journal)
        self.assertFalse(os.path.exists(features_dir))

    def test_run_sh_exports_pythonutf8(self):
        import subprocess

        stub_dir = os.path.join(self.tree.root_path, "bin")
        os.makedirs(stub_dir)
        stub_py = os.path.join(stub_dir, "python3")
        out_file = os.path.join(self.tree.root_path, "utf8.txt")
        with open(stub_py, "w", encoding="utf-8") as f:
            f.write(
                f"#!{sys.executable}\n"
                "import os, subprocess, sys\n"
                "child = subprocess.check_output([sys.executable, '-c', 'import sys; print(sys.flags.utf8_mode)'], text=True).strip()\n"
                f"open({out_file!r}, 'w', encoding='utf-8').write(f'{{os.environ.get(\"PYTHONUTF8\")}}:{{sys.flags.utf8_mode}}:{{child}}')\n"
            )
        os.chmod(stub_py, 0o755)
        env = dict(os.environ, PATH=f"{stub_dir}:{os.environ['PATH']}",
                   PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", LC_ALL="C")
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        result = subprocess.run(["bash", os.path.join(repo_root, "run.sh"), "--help"], env=env)
        self.assertEqual(result.returncode, 0)
        with open(out_file, encoding="utf-8") as f:
            self.assertEqual(f.read(), "1:1:1")

    def _prepare_run_py_sandbox(self, log_body):
        import shutil

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sandbox = os.path.join(self.tree.root_path, "run_py_sandbox")
        modules_dir = os.path.join(sandbox, "modules")
        os.makedirs(modules_dir, exist_ok=True)
        run_py = os.path.join(sandbox, "run.py")
        shutil.copy2(os.path.join(repo_root, "run.py"), run_py)
        shutil.copy2(os.path.join(repo_root, "modules", "cpu.py"), os.path.join(modules_dir, "cpu.py"))
        open(os.path.join(modules_dir, "__init__.py"), "w", encoding="utf-8").close()
        with open(os.path.join(modules_dir, "log.py"), "w", encoding="utf-8") as f:
            f.write(log_body)
        return sandbox, run_py

    def test_run_py_enables_utf8_mode(self):
        import json
        import subprocess

        out_file = os.path.join(self.tree.root_path, "run_py_utf8.json")
        _, run_py = self._prepare_run_py_sandbox(
            "import json, os, subprocess, sys\n"
            "child = subprocess.check_output([sys.executable, '-c', 'import sys; print(sys.flags.utf8_mode)'], text=True).strip()\n"
            f"with open({out_file!r}, 'w', encoding='utf-8') as out:\n"
            "    json.dump({'utf8_mode': sys.flags.utf8_mode, 'pythonutf8': os.environ.get('PYTHONUTF8'), 'child': child, 'argv': sys.argv[1:]}, out)\n"
            "sys.exit(7)\n"
        )

        non_utf8_env = dict(os.environ, PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", LC_ALL="C")
        result = subprocess.run([sys.executable, run_py, "--name", "café.jpg"], env=non_utf8_env)
        self.assertEqual(result.returncode, 7)
        with open(out_file, encoding="utf-8") as f:
            recorded = json.load(f)
        self.assertEqual(recorded["utf8_mode"], 1)
        self.assertEqual(recorded["pythonutf8"], "1")
        self.assertEqual(recorded["child"], "1")
        self.assertEqual(recorded["argv"], ["--name", "café.jpg"])

        # When UTF-8 mode is already on, run.py still sets PYTHONUTF8=1 for child processes.
        c_env = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}
        c_env.update(LC_ALL="C")
        result = subprocess.run([sys.executable, run_py, "--name", "plain"], env=c_env)
        self.assertEqual(result.returncode, 7)
        with open(out_file, encoding="utf-8") as f:
            recorded = json.load(f)
        self.assertEqual(recorded["utf8_mode"], 1)
        self.assertEqual(recorded["pythonutf8"], "1")
        self.assertEqual(recorded["child"], "1")
        self.assertEqual(recorded["argv"], ["--name", "plain"])

        # With -X utf8 and PYTHONUTF8=0, child processes must still inherit PYTHONUTF8=1.
        result = subprocess.run([sys.executable, "-X", "utf8", run_py, "--name", "flag"], env=non_utf8_env)
        self.assertEqual(result.returncode, 7)
        with open(out_file, encoding="utf-8") as f:
            recorded = json.load(f)
        self.assertEqual(recorded["utf8_mode"], 1)
        self.assertEqual(recorded["pythonutf8"], "1")
        self.assertEqual(recorded["child"], "1")
        self.assertEqual(recorded["argv"], ["--name", "flag"])

    def test_run_py_reads_utf8_image_list_without_utf8_env(self):
        import json
        import subprocess

        image_list = os.path.join(self.tree.root_path, "image_list.txt")
        expected = os.path.join(self.tree.root_path, "café.jpg") + "\n"
        with open(image_list, "w", encoding="utf-8") as f:
            f.write(expected)

        out_file = os.path.join(self.tree.root_path, "list_read.json")
        _, run_py = self._prepare_run_py_sandbox(
            "import json, subprocess, sys\n"
            f"engine_text = open({image_list!r}).read()\n"
            f"child_text = subprocess.check_output([sys.executable, '-c', 'import sys; sys.stdout.write(open(' + repr({image_list!r}) + ').read())'], text=True)\n"
            f"with open({out_file!r}, 'w', encoding='utf-8') as out:\n"
            "    json.dump({'engine': engine_text, 'child': child_text}, out)\n"
            "sys.exit(0)\n"
        )

        non_utf8_env = dict(os.environ, PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", LC_ALL="C")
        result = subprocess.run([sys.executable, run_py], env=non_utf8_env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(out_file, encoding="utf-8") as f:
            recorded = json.load(f)
        self.assertEqual(recorded["engine"], expected)
        self.assertEqual(recorded["child"], expected)

    def test_run_py_enables_utf8_mode_on_windows(self):
        import json
        import subprocess

        out_file = os.path.join(self.tree.root_path, "win_utf8.json")
        sandbox, run_py = self._prepare_run_py_sandbox(
            "import json, os, sys\n"
            f"with open({out_file!r}, 'w', encoding='utf-8') as out:\n"
            "    json.dump({'utf8_mode': sys.flags.utf8_mode, 'pythonutf8': os.environ.get('PYTHONUTF8'), 'argv': sys.argv[1:]}, out)\n"
            "sys.exit(7)\n"
        )
        wrapper = os.path.join(sandbox, "win_wrapper.py")
        with open(wrapper, "w", encoding="utf-8") as f:
            f.write(
                "import sys\n"
                f"sys.path.insert(0, {sandbox!r})\n"
                f"sys.argv = [{run_py!r}] + sys.argv[1:]\n"
                "sys.platform = 'win32'\n"
                f"with open({run_py!r}, encoding='utf-8') as fh:\n"
                f"    exec(compile(fh.read(), {run_py!r}, 'exec'), {{'__name__': '__main__', '__file__': {run_py!r}}})\n"
            )

        non_utf8_env = dict(os.environ, PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", LC_ALL="C")
        result = subprocess.run([sys.executable, wrapper, "--name", "café.jpg"], env=non_utf8_env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 7, result.stderr)
        with open(out_file, encoding="utf-8") as f:
            recorded = json.load(f)
        self.assertEqual(recorded["utf8_mode"], 1)
        self.assertEqual(recorded["pythonutf8"], "1")
        self.assertEqual(recorded["argv"], ["--name", "café.jpg"])

    def test_other_cameras_keep_their_configuration(self):
        settings, image_path = self.write_project(perspective_camera(), stopped=False)
        self.run_stage(image_path)
        self.assertEqual(self.read_config(), {**settings, "undistorted_image_max_size": IMAGE_WIDTH})

    def test_panorama_view_width(self):
        self.write_project(panorama_camera(), stopped=False)
        octx = OSFMContext(self.tree.opensfm)
        for cameras, max_size, expected in [
            ([panorama_camera(width=8000)], 8000, 2000),
            ([panorama_camera(width=8000)], 1500, 1500),
            ([panorama_camera("a", 4000), panorama_camera("b", 8000)], 8000, 2000),
            ([perspective_camera(width=9000), panorama_camera(width=4000)], 9000, 1000),
            ([perspective_camera(width=9000)], 9000, None),
        ]:
            with self.subTest(cameras=[(c.projection_type, c.width) for c in cameras], max_size=max_size):
                DataSet(self.tree.opensfm).save_camera_models({c.id: c for c in cameras})
                self.assertEqual(octx.panorama_view_width(max_size), expected)

    def test_free_disk_space_with_brackets_in_folder_name(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        project = os.path.join(tmp.name, "Vigna [2]")
        neighbour = os.path.join(tmp.name, "Vigna 2")
        own_dir = os.path.join(project, "opensfm", "undistorted", "depthmaps")
        other_dir = os.path.join(neighbour, "opensfm", "undistorted", "depthmaps")
        os.makedirs(own_dir)
        os.makedirs(other_dir)
        own_file = os.path.join(own_dir, "a.npz")
        other_file = os.path.join(other_dir, "b.npz")
        open(own_file, "w").close()
        open(other_file, "w").close()

        args = config.config(["--project-path", project])
        tree = types.ODM_Tree(project)
        ODMOpenSfMStage("opensfm", args).free_disk_space(args, {"tree": tree})

        self.assertFalse(os.path.exists(own_file))
        self.assertTrue(os.path.exists(other_file))


if __name__ == "__main__":
    unittest.main()
