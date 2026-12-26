"""A text of the user reaches the program it is meant for exactly as given.

Every test goes through the real runner, modules.system.run, with a stand-in
program that writes down the arguments it got.
"""
import argparse
import contextlib
import ctypes
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from modules import align
from modules import config
from modules import log
from modules import ogctiles
from modules import point_cloud
from modules import system
from modules.exiftool import extract_raw_thermal_image_data
from modules.remote import ToolchainTask
from modules.video import video2dataset

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Every character of the ticket: space, $, parentheses, backtick, ", ; and \
TEXT = 'a $b (c) ` " ; \\ %d%'

STAND_IN = """#!%s
import json, os, sys
with open(os.environ["ARGV_FILE"], "w", encoding="utf-8") as f:
    json.dump(sys.argv[1:], f)
""" % sys.executable


@unittest.skipIf(sys.platform == "win32", "the stand-in programs are POSIX scripts, and Windows refuses these file names")
class TestUserText(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.argv_file = os.path.join(self.root, "argv.json")
        self.bin = os.path.join(self.root, "bin")
        os.mkdir(self.bin)

        env = mock.patch.dict(os.environ, {
            "PATH": self.bin + os.pathsep + os.environ["PATH"],
            "ARGV_FILE": self.argv_file,
        })
        env.start()
        self.addCleanup(env.stop)

    def stand_in(self, name, code=""):
        path = os.path.join(self.bin, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(STAND_IN + code)
        os.chmod(path, 0o755)
        return path

    def argv(self):
        with open(self.argv_file, encoding="utf-8") as f:
            return json.load(f)

    def test_image_name_reaches_exiftool(self):
        tags = {"Emissivity": 0.95, "ObjectDistance": "5 m", "AtmosphericTemperature": "20 C",
                "ReflectedApparentTemperature": "21 C", "IRWindowTemperature": "22 C",
                "IRWindowTransmission": 1, "RelativeHumidity": "50 %", "PlanckR1": 1, "PlanckB": 2,
                "PlanckF": 3, "PlanckO": 4, "PlanckR2": 5}
        # A 1x1 TIFF, because the engine reads the raw image next to the tags
        self.stand_in("exiftool", """
import base64, struct
entries = [(256, 1), (257, 1), (258, 8), (259, 1), (262, 1), (273, 122), (277, 1), (278, 1), (279, 1)]
tiff = b"II*\\0" + struct.pack("<IH", 8, len(entries))
tiff += b"".join(struct.pack("<HHII", tag, 4, 1, value) for tag, value in entries)
tiff += struct.pack("<I", 0) + b"\\x07"
tags = json.loads(%r)
tags["RawThermalImage"] = "base64:" + base64.b64encode(tiff).decode()
print("a warning", file=sys.stderr)
print(json.dumps([tags]))
""" % json.dumps(tags))
        image = os.path.join(self.root, TEXT + ".jpg")

        params, img = extract_raw_thermal_image_data(image)

        self.assertEqual(self.argv(), ["-b", "-x", "ThumbnailImage", "-x", "PreviewImage", "-j", image])
        self.assertEqual(params["Emissivity"], 0.95)
        self.assertEqual(params["RelativeHumidity"], 50)
        self.assertEqual(img.tolist(), [[[7]]])

    def test_video_name_reaches_ffmpeg(self):
        ffmpeg = self.stand_in("ffmpeg", """
with open(sys.argv[9], "w") as f:
    f.write("subtitles")
""")
        video = os.path.join(self.root, TEXT + ".mp4")
        with open(video, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42")

        with mock.patch.object(video2dataset, "get_ffmpeg", return_value=ffmpeg):
            video2dataset.extract_subtitles(video)

        srt = os.path.join(self.root, TEXT + ".srt")
        self.assertEqual(self.argv(), ["-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,mpegts",
                                       "-i", video, "-map", "0:s:0", "-f", "srt", srt + ".tmp",
                                       "-y", "-hide_banner", "-loglevel", "panic"])
        self.assertTrue(os.path.isfile(srt))

    def run_toolchain(self, startup_script):
        """Process a submodel with the options of a job. Return the options
        given and the arguments the engine was started with."""
        submodel = os.path.join(self.root, "submodels", "submodel_0000")
        os.makedirs(submodel)
        boundary = {"type": "FeatureCollection", "name": TEXT, "features": []}
        cameras = {TEXT: {"projection_type": "brown", "focal_x": 0.5}}

        argv = [startup_script, "--project-path", self.root, "--boundary", json.dumps(boundary),
                "--cameras", json.dumps(cameras), "--primary-band", TEXT, "job"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(config, "args", None):
            config.config(argv[1:]) # As run.py does
            ToolchainTask(submodel, None, {"rerun": False}).process_local()

        self.assertTrue(os.path.isfile(os.path.join(submodel, "toolchain_completed.txt")))
        return boundary, cameras, self.argv()

    def check_submodel_argv(self, boundary, cameras, argv):
        self.assertEqual(json.loads(argv[argv.index("--boundary") + 1]), boundary)
        self.assertEqual(json.loads(argv[argv.index("--cameras") + 1]), cameras)
        self.assertEqual(argv[argv.index("--primary-band") + 1], TEXT)
        self.assertEqual(argv[-3:], ["--project-path", os.path.join(self.root, "submodels"), "submodel_0000"])

    def test_options_reach_submodel(self):
        self.check_submodel_argv(*self.run_toolchain(self.stand_in("run.py")))

    def test_options_reach_submodel_on_windows(self):
        # On Windows the engine names run.bat as the program of a submodel.
        # The runner must start run.py with this Python instead.
        script = self.stand_in("run.py", """
assert sys.flags.utf8_mode == 1
""")
        with mock.patch.object(sys, "platform", "win32"):
            result = self.run_toolchain(script)
        self.check_submodel_argv(*result)

    def test_align_file_reaches_gdalwarp(self):
        self.stand_in("gdalwarp")
        srs = 'PROJCS["a $b",GEOGCS["c"]]'
        tif = os.path.join(self.root, TEXT + ".tif")

        out = align.reproject_raster(tif, srs)

        self.assertEqual(self.argv()[:4], ["-t_srs", srs, tif, out])

    def test_submodel_folder_names_reach_lasmerge(self):
        self.stand_in("lasmerge")
        clouds = [os.path.join(self.root, "submodel_" + TEXT, "a.laz"), os.path.join(self.root, "b.laz")]
        out = os.path.join(self.root, "out.laz")

        point_cloud.merge(clouds, out)

        self.assertEqual(self.argv(), ["-i"] + clouds + ["-o", out])

    def test_only_numbers_of_reference_lla_reach_obj2tiles(self):
        self.stand_in("Obj2Tiles")
        obj = os.path.join(self.root, "model.obj")
        lla = os.path.join(self.root, "reference_lla.json")
        for path, content in ((obj, "# obj"), (lla, json.dumps({"latitude": "a $b", "longitude": 1, "altitude": 2}))):
            with open(path, "w") as f:
                f.write(content)

        ogctiles.build_textured_model(obj, os.path.join(self.root, "model"), lla)

        self.assertEqual(self.argv()[-6:], ["--lat", "0", "--lon", "0", "--alt", "0"])


@unittest.skipUnless(sys.platform == "linux", "uses signals and /proc")
class TestRunWithoutShell(unittest.TestCase):
    def test_output_reaches_the_log(self):
        log_json = {"stages": [{"messages": []}], "processes": []}
        with mock.patch.object(log.logger, "json", log_json), \
                contextlib.redirect_stdout(io.StringIO()) as printed:
            system.run([sys.executable, "-c", "import sys; print('one'); print(sys.argv[1], file=sys.stderr)", TEXT])

        self.assertIn(TEXT + "\n", printed.getvalue())
        process = log_json["processes"][0]
        self.assertIsInstance(process["command"], str)
        self.assertEqual(process["exitCode"], 0)
        self.assertCountEqual(process["output"], ["one", TEXT])

    def test_exit_codes_are_those_of_a_shell(self):
        for code, cmd in ((3, [sys.executable, "-c", "raise SystemExit(3)"]),
                          (137, [sys.executable, "-c", "import os; os.kill(os.getpid(), 9)"]),
                          (127, ["no-such-program-of-aidm"])):
            with self.assertRaises(system.SubprocessException) as raised:
                system.run(cmd, quiet=True)
            self.assertEqual(raised.exception.errorCode, code)
        self.assertEqual(system.running_subprocesses, [])

    def test_cwd_changes_working_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            expected = os.path.realpath(tmp)
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                system.run([sys.executable, "-c", "import os; print(os.getcwd())"], quiet=True, cwd=tmp)
            self.assertEqual(os.path.realpath(printed.getvalue().strip()), expected)

    def test_stopping_the_job_stops_the_program(self):
        # The program prints its PID, which reaches this test through the
        # output of the engine process that runs it
        program = "import os, time; print(os.getpid(), flush=True); time.sleep(60)"
        engine = subprocess.Popen(
            [sys.executable, "-c", "import sys; from modules import system; "
                                   "system.run([sys.executable, '-c', sys.argv[1]], quiet=True)", program],
            cwd=ROOT, stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONUNBUFFERED": "1"})
        try:
            pid = int(engine.stdout.readline())
            engine.send_signal(signal.SIGTERM)
            self.assertEqual(engine.wait(timeout=20), 1)
            for _ in range(100):
                if not self.is_running(pid):
                    break
                time.sleep(0.1)
            self.assertFalse(self.is_running(pid))
        finally:
            engine.kill()
            engine.wait()
            engine.stdout.close()

    @staticmethod
    def is_running(pid):
        """A stopped program that nobody waited for stays as a zombie"""
        try:
            with open("/proc/%s/stat" % pid) as f:
                return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except (FileNotFoundError, ProcessLookupError):
            return False


class TestProjectPath(unittest.TestCase):
    def snapshot(self, root):
        entries = []
        for folder, dirs, files in os.walk(root):
            dirs.sort()
            for name in sorted(files):
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    entries.append((os.path.relpath(path, root), f.read()))
        return entries

    def make_project(self, parent, name):
        project = os.path.join(parent, name)
        os.makedirs(os.path.join(project, "opensfm"))
        os.makedirs(os.path.join(project, "images"))
        with open(os.path.join(project, "options.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        with open(os.path.join(project, "opensfm", "keep.txt"), "w", encoding="utf-8") as f:
            f.write("keep")
        return project

    def test_finds_unsafe_chars_on_posix(self):
        with mock.patch.object(sys, "platform", "linux"):
            for path, expected in (
                ("/tmp/a$b/proj", "$"),
                ("/tmp/a${b}/proj", "$"),
                ("/tmp/a$(b)/proj", "$"),
                ("/tmp/a$1/proj", "$"),
                ("/tmp/a$?/proj", "$"),
                ("/tmp/a$$/proj", "$"),
                ("/tmp/a$/proj", "$"),
                ("/tmp/a`b/proj", "`"),
                ('/tmp/a"b/proj', '"'),
                ("/tmp/a\\b/proj", "\\"),
                ("/tmp/a ' & ; (b) café/proj", None),
                ("/tmp/a%TEMP%b/proj", None),
            ):
                with self.subTest(path=path):
                    self.assertEqual(system.find_unsafe_shell_char(path), expected)

    def test_finds_unsafe_chars_on_windows(self):
        with mock.patch.object(sys, "platform", "win32"):
            for path, expected in (
                (r"C:\work\%TEMP%\proj", "%"),
                (r"C:\work\a%b%c\proj", "%"),
                (r'C:\work\a"b\proj', '"'),
                (r"C:\work\proj", None),
                (r"C:\work\50% done\proj", None),
                (r"C:\work\a%%b\proj", None),
                (r"C:\work\a ' & ; (b) café\proj", None),
            ):
                with self.subTest(path=path):
                    self.assertEqual(system.find_unsafe_shell_char(path), expected)

    @unittest.skipIf(sys.platform == "win32", "POSIX paths cannot be created on Windows")
    def test_run_stops_before_changing_files_for_unsafe_project_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            for label, name, ch in (
                ("dollar", "proj_$HOME", "$"),
                ("backtick", "proj_`id`", "`"),
                ("quote", 'proj_"x"', '"'),
                ("backslash", "proj_a\\b", "\\"),
            ):
                with self.subTest(case=label):
                    project = self.make_project(tmp, name)
                    before = self.snapshot(project)
                    res = subprocess.run(
                        [sys.executable, os.path.join(ROOT, "run.py"), "--project-path", tmp, "--rerun-all", name],
                        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                    )
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn(project, res.stdout)
                    self.assertIn("'%s'" % ch, res.stdout)
                    self.assertEqual(self.snapshot(project), before)

    def windows_with_code_page(self, code_page):
        """Let modules.system see a Windows system with this code page."""
        windll = mock.Mock()
        windll.kernel32.GetACP.return_value = code_page
        for patch in (mock.patch.object(sys, "platform", "win32"),
                      mock.patch.object(ctypes, "windll", windll, create=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_project_path_outside_ascii_stops_on_windows(self):
        self.windows_with_code_page(1252)
        for path, ch in (
            ("/jobs/café/proj", "é"),
            ("/jobs/plain/projé", "é"),
            ("/jobs/日本/proj/submodels/submodel_0000/opensfm", "日"),
        ):
            with self.subTest(path=path):
                with self.assertRaises(system.ExitException) as raised:
                    system.check_project_path(path)
                self.assertIn(os.path.abspath(path), str(raised.exception))
                self.assertIn("'%s'" % ch, str(raised.exception))

    @unittest.skipIf(sys.platform == "win32", "stands in for Windows on POSIX")
    def test_relative_project_path_counts_its_parent_folders_on_windows(self):
        self.windows_with_code_page(1252)
        with mock.patch.object(os, "getcwd", return_value="/jobs/café"):
            with self.assertRaises(system.ExitException) as raised:
                system.check_project_path("proj")
        self.assertIn("/jobs/café/proj", str(raised.exception))

    def test_plain_project_path_passes_on_windows(self):
        self.windows_with_code_page(1252)
        system.check_project_path("/jobs/a ' & ; (b) 50% done/proj_1")

    def test_project_path_outside_ascii_passes_where_opensfm_opens_it(self):
        with mock.patch.object(sys, "platform", "linux"):
            system.check_project_path("/jobs/café/日本")
        self.windows_with_code_page(65001)
        system.check_project_path("/jobs/café/日本")

    @unittest.skipIf(sys.platform == "win32", "stands in for Windows on POSIX")
    def test_run_stops_before_changing_files_for_project_path_outside_ascii_on_windows(self):
        # run.py imports its modules as on this system, then sees a Windows with code page 1252
        start = (
            "import ctypes, runpy, sys\n"
            "from unittest import mock\n"
            "import stages.odm_app\n"
            "sys.platform = 'win32'\n"
            "ctypes.windll = mock.Mock()\n"
            "ctypes.windll.kernel32.GetACP.return_value = 1252\n"
            "sys.argv[0] = 'run.py'\n"
            "runpy.run_path('run.py', run_name='__main__')\n"
        )

        def run(*args):
            return subprocess.run([sys.executable, "-X", "utf8", "-c", start, *args], cwd=ROOT, encoding="utf-8",
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        with tempfile.TemporaryDirectory() as tmp:
            project = self.make_project(tmp, "projé")
            before = self.snapshot(project)
            res = run("--project-path", tmp, "--rerun-all", "projé")
            self.assertEqual(res.returncode, 1, res.stdout)
            self.assertIn("Cannot use project path %s" % project, res.stdout)
            self.assertEqual(self.snapshot(project), before)

            for option in ("--help", "--version"):
                with self.subTest(option=option):
                    res = run("--project-path", tmp, option, "projé")
                    self.assertEqual(res.returncode, 0, res.stdout)

    @unittest.skipIf(sys.platform == "win32", "POSIX paths cannot be created on Windows")
    def test_run_stops_for_relative_path_inside_unsafe_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = os.path.join(tmp, "dir_$x")
            project = self.make_project(parent, "proj")
            before = self.snapshot(project)
            res = subprocess.run(
                [sys.executable, os.path.join(ROOT, "run.py"), "--project-path", ".", "proj"],
                cwd=parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(project, res.stdout)
            self.assertIn("'$'", res.stdout)
            self.assertEqual(self.snapshot(project), before)

    @unittest.skipIf(sys.platform == "win32", "POSIX paths cannot be created on Windows")
    def test_submodel_stops_before_changing_files_for_unsafe_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            submodels = os.path.join(tmp, "project", "submodels")
            submodel = self.make_project(submodels, "submodel_$x")
            before = self.snapshot(submodel)
            argv = [sys.executable, os.path.join(ROOT, "run.py"), "--project-path", submodels, "submodel_$x"]
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                with self.assertRaises(system.SubprocessException) as raised:
                    system.run_submodel(argv)
            self.assertEqual(raised.exception.errorCode, 1)
            self.assertIn(submodel, printed.getvalue())
            self.assertIn("'$'", printed.getvalue())
            self.assertEqual(self.snapshot(submodel), before)

    @unittest.skipIf(sys.platform == "win32", "POSIX paths cannot be created on Windows")
    def test_split_stage_stops_before_writes_or_reconstruction_for_unsafe_submodel_path(self):
        from stages import splitmerge
        from modules import types

        with tempfile.TemporaryDirectory() as tmp:
            project = self.make_project(tmp, "proj")
            os.makedirs(os.path.join(project, "opensfm", "exif"))
            os.makedirs(os.path.join(project, "opensfm", "features"))
            os.makedirs(os.path.join(project, "opensfm", "matches"))
            os.makedirs(os.path.join(project, "submodels"))
            with open(os.path.join(project, "opensfm", "image_list.txt"), "w", encoding="utf-8") as f:
                f.write("")
            with open(os.path.join(project, "image_groups.txt"), "w", encoding="utf-8") as f:
                f.write("")
            geo_file = os.path.join(project, "geo.txt")
            with open(geo_file, "w", encoding="utf-8") as f:
                f.write("EPSG:4326\n")

            clean_sp = os.path.join(project, "submodels", "submodel_0000", "opensfm")
            bad_sp = os.path.join(project, "submodels", "submodel_$x", "opensfm")
            for sp in (clean_sp, bad_sp):
                os.makedirs(sp)
                os.makedirs(os.path.join(sp, "..", "images"))

            with mock.patch.object(config, "args", None):
                args = config.config(["--project-path", tmp, "proj"], parser=argparse.ArgumentParser())
            args.project_path = project

            outputs = {
                "tree": types.ODM_Tree(project, geo_file=geo_file),
                "reconstruction": types.ODM_Reconstruction([]),
            }
            mds = mock.Mock()
            mds.get_submodel_paths.return_value = [clean_sp, bad_sp]

            with mock.patch.object(splitmerge.metadataset, "MetaDataSet", return_value=mds), \
                    mock.patch.object(subprocess, "Popen", side_effect=AssertionError("shell command ran")) as popen:
                stage = splitmerge.ODMSplitStage("split", args)
                with self.assertRaises(system.ExitException) as raised:
                    stage.process(args, outputs)

            self.assertIn(bad_sp, str(raised.exception))
            self.assertIn("'$'", str(raised.exception))
            self.assertFalse(os.path.exists(os.path.join(clean_sp, "..", "geo.txt")))
            self.assertFalse(os.path.exists(os.path.join(bad_sp, "..", "geo.txt")))
            popen.assert_not_called()

    @unittest.skipIf(sys.platform == "win32", "POSIX paths cannot be created on Windows")
    def test_run_accepts_safe_special_characters_in_project_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            name = "a ' & ; (b) café"
            project = os.path.join(tmp, name)
            os.makedirs(os.path.join(project, "images"))
            res = subprocess.run(
                [sys.executable, os.path.join(ROOT, "run.py"), "--project-path", tmp, name],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.assertNotIn("Cannot use project path", res.stdout)
            self.assertIn("Not enough supported images", res.stdout)


if __name__ == "__main__":
    unittest.main()
