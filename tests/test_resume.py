import json
import multiprocessing
import os
import shutil
import signal
import sys
import tempfile
import unittest
from unittest import mock

from modules.journal import FILENAME, IMAGE_FILES, RunJournal
from modules import config
from modules.remote import ReconstructionTask, ToolchainTask
from modules.utils import get_processing_results_paths

KILLED = -signal.SIGKILL

# Work that may run again after a stop, because it is quick. The tracks are kept
# with the reconstruction. What the opensfm stage does after the reconstruction
# runs again when the stop was in that stage.
MAY_REPEAT = {"create_tracks", "compute_statistics", "export_geocoords", "undistort", "export_visualsfm", "export_ply"}


def repeated(before, after):
    """Work that was followed by other work in the first run and is done again"""
    def names(work):
        return {w for w in work if w.split(":")[0] not in MAY_REPEAT}
    return names(before[:-1]) & names(after)


def differences(actual, expected):
    return {k: (actual.get(k), expected.get(k)) for k in set(actual) | set(expected)
            if actual.get(k) != expected.get(k)}


def kill_and_resume(job):
    """
    Kill a run after one file operation and start it again
    :return what is wrong afterwards, None if nothing is
    """
    from resume_engine import Engine, tree
    folder, source, options, kill_at, expected, no_repeat, before_start = job
    project = os.path.join(folder, "killed-%d" % kill_at, "project")
    shutil.copytree(source, project, symlinks=True)
    engine = Engine(project, before_start=before_start)
    problems = []
    try:
        code = engine.start(*options, kill_at=kill_at)
        before = engine.work
        if code != KILLED:
            problems.append("the first run ended with %s" % code)
        code = engine.start(*options)
        if code != 0:
            problems.append("the second run ended with %s: %s" % (code, engine.log[-2000:]))
        different = differences(tree(project), expected)
        if different:
            problems.append("different files: %s" % dict(list(different.items())[:3]))
        if no_repeat and repeated(before, engine.work):
            problems.append("done again: %s" % repeated(before, engine.work))
    finally:
        shutil.rmtree(os.path.dirname(project))
    if problems:
        return "killed after %d, during %s: %s" % (kill_at, before[-1:], "; ".join(problems))


class EngineTest(unittest.TestCase):
    def setUp(self):
        from resume_engine import Engine, make_project, tree, read
        self.Engine, self.make_project, self.tree, self.read = Engine, make_project, tree, read
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.count = 0

    def project(self, source=None):
        self.count += 1
        path = os.path.join(self.tmp, "p%d" % self.count, "project")
        if source is None:
            return self.make_project(path)
        shutil.copytree(source, path, symlinks=True)
        return path

    def start(self, engine, *options, code=0, **kwargs):
        result = engine.start(*options, **kwargs)
        self.assertEqual(result, code, engine.log[-3000:])

    def assertSameTree(self, project, expected, message=""):
        self.assertEqual(differences(self.tree(project), expected), {}, message)

    def assertNoRepeat(self, before, after, message):
        self.assertEqual(repeated(before, after), set(), message)

    def submodel_on_another_machine(self):
        """What a node gets from a split job, with the images in its own folder"""
        project = self.project()
        opensfm = os.path.join(project, "opensfm")
        for folder in ["features", "matches", "exif"]:
            os.makedirs(os.path.join(opensfm, folder))
            open(os.path.join(opensfm, folder, "empty"), "w").close()
        images = ["img_%d.jpg" % i for i in range(4)]
        for name, content in {
            "reconstruction.json": json.dumps([{"cameras": {}, "points": {}, "shots": {i: {} for i in images},
                                                "made_of": "the aligned one of the split job"}]),
            "tracks.csv": "tracks of the split job",
            "camera_models.json": "{}",
        }.items():
            with open(os.path.join(opensfm, name), "w") as f:
                f.write(content)
        return project

    def kill_everywhere(self, *options, source=None, step=1, no_repeat=True, before_start=None):
        """
        Kill the engine after every file operation, start it again, and compare
        the project with one that was never stopped
        """
        source = self.project(source)
        reference = self.project(source)
        engine = self.Engine(reference, before_start=before_start)
        self.start(engine, *options)
        expected = self.tree(reference)
        self.assertNotIn(FILENAME, expected)
        self.assertGreater(engine.operations, 50)

        # The last operation deletes the journal, and the run has ended
        jobs = [(self.tmp, source, options, n, expected, no_repeat, before_start)
                for n in range(1, engine.operations, step)]
        # Without the default handler a worker answers the end of the pool with
        # the handler of the engine, which can wait for a lock for ever
        pool = multiprocessing.get_context("fork").Pool(
            os.cpu_count(), signal.signal, (signal.SIGTERM, signal.SIG_DFL))
        with pool:
            problems = [p for p in pool.imap_unordered(kill_and_resume, jobs) if p]
            pool.close()
            pool.join()
        self.assertEqual(problems[:5], [], "%d of %d kills went wrong" % (len(problems), len(jobs)))


@unittest.skipIf(sys.platform == "win32", "needs os.fork")
class TestResume(EngineTest):
    def test_kill_at_any_moment(self):
        self.kill_everywhere()

    def test_kill_at_any_moment_optimize_disk_space(self):
        self.kill_everywhere("--optimize-disk-space")

    def test_kill_at_any_moment_fast_orthophoto(self):
        self.kill_everywhere("--fast-orthophoto", "--optimize-disk-space", step=3)

    def test_kill_at_any_moment_rolling_shutter(self):
        # The correction changes the features, so they are computed again
        self.kill_everywhere("--rolling-shutter", step=2, no_repeat=False)

    def test_kill_at_any_moment_multispectral(self):
        from resume_engine import two_bands
        self.kill_everywhere(before_start=two_bands)

    def test_kill_at_any_moment_of_a_split_job(self):
        self.kill_everywhere("--split", "3")

    def test_kill_at_any_moment_of_a_split_job_optimize_disk_space(self):
        self.kill_everywhere("--split", "3", "--optimize-disk-space", step=5)

    def test_finished_submodel_starts_again_after_the_disk_space_option(self):
        source = self.submodel_on_another_machine()
        engine = self.Engine(source)
        self.start(engine, "--skip-report", "--optimize-disk-space")
        expected = self.tree(source)
        self.start(engine, "--skip-report", "--optimize-disk-space")
        self.assertSameTree(source, expected)

    def test_kill_at_any_moment_of_a_split_job_rolling_shutter(self):
        self.kill_everywhere("--split", "3", "--rolling-shutter", step=7, no_repeat=False)

    def test_submodel_on_another_machine_keeps_its_input(self):
        source = self.submodel_on_another_machine()
        self.kill_everywhere("--skip-report", source=source)
        self.kill_everywhere("--skip-report", "--optimize-disk-space", source=source, step=5)

        self.start(self.Engine(source), "--skip-report")
        self.assertIn("geo(the aligned one of the split job)",
                      self.read(os.path.join(source, "opensfm", "reconstruction.json")))
        self.assertTrue(os.path.isfile(os.path.join(source, "opensfm", "features", "empty")))

    def test_reconstruction_on_another_machine(self):
        source = self.project()
        os.makedirs(os.path.join(source, "opensfm"))
        open(os.path.join(source, "opensfm", "split_merge_stop_at_reconstruction.txt"), "w").close()
        self.kill_everywhere("--skip-report", source=source, step=2)

    def test_download_of_a_submodel_that_stops_halfway(self):
        # The first attempt is on a cluster node, the second one on this machine
        source = self.submodel_on_another_machine()
        reference = self.project(source)
        self.start(self.Engine(reference), "--skip-report")

        project = self.project(source)
        engine = self.Engine(project)
        self.kill_during(engine, "odm_meshing", "--skip-report")
        dsm = os.path.join(project, "odm_dem", "dsm.tif")

        def stop_halfway(done, **kwargs):
            os.makedirs(os.path.dirname(dsm))
            open(dsm, "w").close()
            done(error=RuntimeError("connection lost"))

        results = []
        task = ToolchainTask(project, None, {"rerun": False, "journal": None})
        with mock.patch.object(task, "execute_remote_task", side_effect=stop_halfway):
            task.process_remote(lambda error=None, partial=False: results.append(error))
        self.assertIsInstance(results[0], RuntimeError)
        self.assertFalse(os.path.exists(os.path.join(project, "toolchain_completed.txt")))

        self.start(engine, "--skip-report")
        self.assertSameTree(project, self.tree(reference))

    def test_downloaded_submodel_has_no_journal(self):
        project = self.submodel_on_another_machine()
        task = ToolchainTask(project, None, {"rerun": False, "journal": None})
        with mock.patch.object(task, "execute_remote_task", side_effect=lambda done, **kwargs: done()):
            task.process_remote(lambda error=None, partial=False: None)
        self.assertTrue(os.path.exists(os.path.join(project, "toolchain_completed.txt")))
        self.assertNotIn(FILENAME, os.listdir(project))

    def test_reconstruction_download_that_stops_halfway(self):
        project = self.project()
        opensfm = os.path.join(project, "opensfm")
        os.makedirs(opensfm)

        def stop_halfway(done, **kwargs):
            for folder in ["features", "matches"]:
                os.makedirs(os.path.join(opensfm, folder))
            open(os.path.join(opensfm, "tracks.csv"), "w").close()
            done(error=RuntimeError("connection lost"))

        commands = []

        def run(octx, command):
            commands.append(command.split()[0])
            if command.startswith("reconstruct"):
                with open(octx.path("reconstruction.json"), "w") as f:
                    f.write("[{}]")

        journal = RunJournal(project, config.processopts)
        journal.begin("split", has_steps=True)
        task = ReconstructionTask(project, None, {
            "rerun": False, "journal": journal, "sfm_algorithm": "incremental", "rolling_shutter": False})
        with mock.patch.object(task, "execute_remote_task", side_effect=stop_halfway), \
                mock.patch("modules.osfm.OSFMContext.run", run), \
                mock.patch("modules.osfm.OSFMContext.check_merge_partial_reconstructions"):
            task.process_remote(lambda error=None, partial=False: None)
            self.assertFalse(journal.has_step("reconstruct/project"))
            task.process_local()
        self.assertEqual(commands, ["detect_features", "match_features", "create_tracks", "reconstruct"])
        self.assertTrue(journal.has_step("reconstruct/project"))

    def test_changed_option_in_a_submodel_keeps_its_input(self):
        project = self.submodel_on_another_machine()
        engine = self.Engine(project)
        self.start(engine, "--skip-report")
        self.start(engine, "--skip-report", "--ignore-gsd")
        self.assertNotIn("reconstruct", engine.work)
        self.assertIn("undistort", engine.work)
        self.assertIn('"geo(the aligned one of the split job)"',
                      self.read(os.path.join(project, "opensfm", "reconstruction.json")))

        # Another change, and the run ends before the last stage
        self.start(engine, "--skip-report", "--end-with", "opensfm")
        self.assertNotIn("reconstruct", engine.work)
        self.assertIn("undistort", engine.work)
        self.assertIn('"geo(the aligned one of the split job)"',
                      self.read(os.path.join(project, "opensfm", "reconstruction.json")))
        self.assertFalse(os.path.exists(os.path.join(project, "odm_orthophoto", "odm_orthophoto.tif")))

    def test_two_kills_in_a_row(self):
        reference = self.project()
        engine = self.Engine(reference)
        self.start(engine)
        expected = self.tree(reference)
        operations = engine.operations

        for first in range(5, operations, 23):
            for second in range(1, operations - first, 29):
                with self.subTest(first=first, second=second):
                    project = self.project()
                    engine = self.Engine(project)
                    self.start(engine, code=KILLED, kill_at=first)
                    before = engine.work
                    # A second start that has less to do can end before the kill
                    self.assertIn(engine.start(kill_at=second), [KILLED, 0])
                    self.assertNoRepeat(before, engine.work, "second start")
                    before = engine.work or before
                    self.start(engine)
                    self.assertNoRepeat(before, engine.work, "third start")
                    self.assertSameTree(project, expected)
                    shutil.rmtree(os.path.dirname(project))

    def kill_during(self, engine, work, *options):
        """Kill the engine in the middle of the work with this name"""
        def started(kill_at=None):
            project = self.project(engine.project)
            probe = self.Engine(project)
            probe.start(*options, kill_at=kill_at)
            shutil.rmtree(os.path.dirname(project))
            self.last = probe.operations
            return work in probe.work

        self.assertTrue(started(), "%s never runs" % work)
        low, high = 1, self.last
        while low < high:
            middle = (low + high) // 2
            if started(middle):
                high = middle
            else:
                low = middle + 1
        # Two operations later the first file of this work is half written
        self.start(engine, *options, code=KILLED, kill_at=low + 2)
        self.assertEqual(engine.work[-1], work)

    def test_other_options_after_a_kill(self):
        reference = self.project()
        self.start(self.Engine(reference), "--feature-type", "orb")
        project = self.project()
        engine = self.Engine(project)
        self.kill_during(engine, "odm_meshing")
        self.start(engine, "--feature-type", "orb")
        self.assertIn("detect_features", engine.work)
        self.assertSameTree(project, self.tree(reference))

    def test_automatic_boundary_reaches_the_georeferencing_after_a_kill(self):
        options = ["--auto-boundary", "--auto-boundary-distance", "10", "--crop", "0"]
        reference = self.project()
        self.start(self.Engine(reference), *options)
        self.assertIn("odm_georeferencing/odm_georeferenced_model.bounds.geojson", self.tree(reference))

        project = self.project()
        engine = self.Engine(project)
        self.kill_during(engine, "odm_georeferencing", *options)
        self.start(engine, *options)
        self.assertNotIn("odm_filterpoints", engine.work)
        self.assertSameTree(project, self.tree(reference))

    def test_automatic_boundary_in_a_start_from_the_georeferencing(self):
        bounds = "odm_georeferencing/odm_georeferenced_model.bounds.geojson"
        options = ["--auto-boundary", "--auto-boundary-distance", "10"]
        reference = self.project()
        self.start(self.Engine(reference), *options, "--crop", "0")

        project = self.project()
        engine = self.Engine(project)
        self.start(engine, *options)
        self.assertNotIn(bounds, self.tree(project))
        self.start(engine, *options, "--crop", "0")
        self.assertEqual(engine.work[0], "odm_georeferencing")
        self.assertEqual(self.tree(project).get(bounds), self.tree(reference)[bounds])

    def assertCopied(self, copies, project):
        results = {k: v for k, v in self.tree(project).items()
                   if k.split(os.sep)[0] in get_processing_results_paths()}
        self.assertIn("odm_orthophoto/odm_orthophoto.tif", results)
        self.assertEqual(differences(self.tree(copies), results), {})

    def test_copies_stay_until_there_are_new_results(self):
        project = self.project()
        copies = project + "-copies"
        engine = self.Engine(project)
        self.start(engine, "--copy-to", copies)
        self.assertCopied(copies, project)
        old = self.tree(copies)

        engine.fail_at = "odm_orthophoto"
        for _ in range(2):
            self.assertNotEqual(engine.start("--copy-to", copies, "--feature-type", "orb"), 0)
            self.assertEqual(differences(self.tree(copies), old), {})

        engine.fail_at = None
        self.start(engine, "--copy-to", copies, "--feature-type", "orb")
        self.assertCopied(copies, project)
        self.assertNotEqual(self.tree(copies), old)

    def test_copies_after_end_with(self):
        for change, stage in [("--feature-type orb", "opensfm"), ("--mesh-size 1000", "odm_report")]:
            with self.subTest(change=change, end_with=stage):
                project = self.project()
                copies = project + "-copies"
                options = ["--copy-to", copies]
                engine = self.Engine(project)
                self.start(engine, *options)
                old = self.tree(copies)
                options += change.split()
                self.start(engine, *options, "--end-with", stage)
                self.assertEqual(differences(self.tree(copies), old), {})
                if stage == "odm_report":
                    # The stand-in for a mesh does not depend on the option
                    for folder, _, names in os.walk(os.path.join(project, "odm_texturing")):
                        for name in names:
                            with open(os.path.join(folder, name), "a") as f:
                                f.write("new")
                self.start(engine, *options)
                self.assertCopied(copies, project)

    def test_copies_that_are_the_same_stay(self):
        project = self.project()
        copies = project + "-copies"
        engine = self.Engine(project)
        self.start(engine, "--copy-to", copies)

        def inodes():
            return {f: os.stat(os.path.join(copies, f)).st_ino for f in self.tree(copies)}
        before = inodes()
        self.start(engine, "--copy-to", copies)
        self.assertEqual(inodes(), before)

    def test_kill_while_the_results_are_copied(self):
        source = self.project()
        self.start(self.Engine(source), "--end-with", "odm_report")
        reference = self.project(source)
        engine = self.Engine(reference)
        self.start(engine, "--copy-to", reference + "-copies")

        for kill_at in range(1, engine.operations, 3):
            with self.subTest(kill_at=kill_at):
                project = self.project(source)
                engine = self.Engine(project)
                self.start(engine, "--copy-to", project + "-copies", code=KILLED, kill_at=kill_at)
                self.start(engine, "--copy-to", project + "-copies")
                self.assertCopied(project + "-copies", project)

    def test_kill_while_the_3d_tiles_are_made(self):
        from resume_engine import TILESET, textured_model_tiles
        reference = self.project()
        self.start(self.Engine(reference, before_start=textured_model_tiles), "--3d-tiles")
        turned = json.loads(self.read(os.path.join(reference, "3d_tiles", "model", "tileset.json")))
        self.assertNotEqual(turned, TILESET)

        # Every start has to end with the turned model
        self.kill_everywhere("--3d-tiles", before_start=textured_model_tiles)

    def test_other_options_after_a_failure(self):
        project = self.project()
        engine = self.Engine(project, fail_at="odm_orthophoto")
        self.assertNotEqual(engine.start(), 0)
        engine.fail_at = None
        self.start(engine, "--mesh-size", "1000")
        self.assertEqual(engine.work[0], "odm_meshing")
        self.assertIn("odm_orthophoto", engine.work)

    def test_options_of_a_start_that_was_killed_early_are_not_lost(self):
        project = self.project()
        engine = self.Engine(project)
        self.kill_during(engine, "odm_orthophoto")
        # Killed before it gets to the stage that the option changes
        self.start(engine, "--mesh-size", "1000", code=KILLED, kill_at=4)
        self.assertEqual(engine.work, [])
        self.start(engine, "--mesh-size", "1000")
        self.assertEqual(engine.work[0], "odm_meshing")

    def test_features_of_another_type_are_not_kept(self):
        # Without GPS and GPU the matcher needs HAHOG features
        def no_gps():
            import modules.photo
            real = modules.photo.ODM_Photo.__init__

            def init(photo, path):
                real(photo, path)
                photo.latitude = photo.longitude = None
            modules.photo.ODM_Photo.__init__ = init

        def no_gps_with_gpu():
            no_gps()
            import modules.osfm
            modules.osfm.has_gpu = lambda args: True

        project = self.project(self.make_project(os.path.join(self.tmp, "many"), images=32))
        engine = self.Engine(project, fail_at="match_features", before_start=no_gps_with_gpu)
        self.assertNotEqual(engine.start(), 0)
        self.assertIn("matcher_type: GPU_HAMMING", self.read(os.path.join(project, "opensfm", "config.yaml")))
        engine.fail_at = None
        engine.before_start = no_gps
        self.start(engine)
        self.assertIn("feature_type: HAHOG", self.read(os.path.join(project, "opensfm", "config.yaml")))
        self.assertIn("detect_features", engine.work)

    def test_kill_on_a_finished_project(self):
        source = self.project()
        self.start(self.Engine(source))
        reference = self.project(source)
        engine = self.Engine(reference)
        self.start(engine, "--mesh-size", "1000")
        self.assertEqual(engine.work[0], "odm_meshing")
        expected = self.tree(reference)

        for n in range(1, engine.operations + 1, 3):
            with self.subTest(killed_after=n):
                project = self.project(source)
                engine = self.Engine(project)
                self.start(engine, "--mesh-size", "1000", code=KILLED, kill_at=n)
                self.start(engine, "--mesh-size", "1000")
                self.assertNotIn("detect_features", engine.work)
                self.assertNotIn("reconstruct", engine.work)
                self.assertSameTree(project, expected)
                shutil.rmtree(os.path.dirname(project))

    def test_end_with_after_a_kill(self):
        reference = self.project()
        self.start(self.Engine(reference))
        project = self.project()
        engine = self.Engine(project)
        self.kill_during(engine, "odm_orthophoto")

        self.start(engine, "--end-with", "odm_dem")
        self.assertEqual(engine.work, [])
        self.assertNotIn(FILENAME, os.listdir(project))
        self.start(engine)
        self.assertEqual(engine.work, ["odm_orthophoto", "odm_report", "odm_postprocess"])
        self.assertSameTree(project, self.tree(reference))

    def test_end_with_leaves_no_results_of_the_old_options(self):
        cloud = "opensfm/undistorted/openmvs/scene_dense_dense_filtered.ply"
        source = self.project()
        self.start(self.Engine(source))
        for options, stage in [
            (["--feature-type", "orb"], "opensfm"),
            (["--mesh-size", "1000"], "odm_meshing"),
            # Read after the last stage of the run
            (["--mesh-size", "1000"], "opensfm"),
        ]:
            with self.subTest(options=options, end_with=stage):
                reference = self.project(source)
                engine = self.Engine(reference)
                self.start(engine, *options)
                everything = engine.work

                project = self.project(source)
                engine = self.Engine(project)
                self.start(engine, *options, "--end-with", stage)
                done = engine.work
                files = self.tree(project)
                for path in ["odm_texturing/odm_textured_model_geo.obj", "odm_dem/dsm.tif",
                             "odm_orthophoto/odm_orthophoto.tif"]:
                    self.assertNotIn(path, set(files))
                self.assertEqual(cloud in files, "--mesh-size" in options)
                self.assertEqual("odm_meshing/odm_mesh.ply" in files, stage == "odm_meshing")

                # The same start again has nothing to do and deletes nothing
                self.start(engine, *options, "--end-with", stage)
                self.assertEqual(engine.work, [])
                self.assertSameTree(project, files)

                self.start(engine, *options)
                self.assertEqual(done + engine.work, everything)

                # The list of images holds the path of the project that was copied
                expected = self.tree(reference)
                expected["opensfm/image_list.txt"] = self.tree(project)["opensfm/image_list.txt"]
                self.assertSameTree(project, expected)

    def test_end_with_deletes_only_what_the_option_changes(self):
        project = self.project()
        engine = self.Engine(project)
        self.start(engine)
        files = self.tree(project)
        self.start(engine, "--end-with", "opensfm")
        self.assertEqual(engine.work, [])
        self.assertSameTree(project, files)

        # An explicit rerun leaves the results of the other stages
        for rerun in ["--rerun", "--rerun-from"]:
            self.start(engine, "--mesh-size", "1000", rerun, "odm_meshing", "--end-with", "odm_meshing")
            self.assertEqual(engine.work, ["odm_meshing"])
            self.assertEqual(set(self.tree(project)), set(files))

    def test_disk_space_option_on_a_finished_project(self):
        for more in [[], ["--fast-orthophoto"], ["--auto-boundary", "--auto-boundary-distance", "10"]]:
            with self.subTest(options=more):
                project = self.project()
                engine = self.Engine(project)
                self.start(engine, "--optimize-disk-space", *more)
                files = self.tree(project)
                # The second of these starts no longer has the option
                for options in [["--optimize-disk-space"], [], []]:
                    self.start(engine, *options, *more)
                    self.assertEqual(engine.work, [])
                    self.assertSameTree(project, files)

    def test_changed_option_after_the_disk_space_option(self):
        for option, first in [
            (["--pc-filter", "1"], "detect_features"),
            (["--pc-sample", "1"], "detect_features"),
            (["--fast-orthophoto"], "detect_features"),
            (["--mesh-size", "1000"], "detect_features"),
            (["--texturing-single-material"], "detect_features"),
            (["--crop", "1"], "detect_features"),
            (["--dem-resolution", "1"], "odm_dem"),
        ]:
            with self.subTest(option=option):
                reference = self.project()
                self.start(self.Engine(reference), "--optimize-disk-space", *option)
                expected = self.tree(reference)

                project = self.project()
                engine = self.Engine(project)
                self.start(engine, "--optimize-disk-space")
                self.start(engine, "--optimize-disk-space", *option)
                self.assertEqual(engine.work[0], first)
                self.assertSameTree(project, expected)

                project = self.project()
                engine = self.Engine(project, fail_at="odm_orthophoto")
                self.assertNotEqual(engine.start("--optimize-disk-space"), 0)
                engine.fail_at = None
                self.start(engine, "--optimize-disk-space", *option)
                self.assertEqual(engine.work[0], first)
                self.assertSameTree(project, expected)

    def test_results_of_earlier_options_stay_after_the_disk_space_option(self):
        reference = self.project()
        self.start(self.Engine(reference), "--optimize-disk-space", "--dsm")
        expected = self.tree(reference)
        # The stand-ins of the later stages do not make these
        earlier = {path: b"made with the earlier options" for path in [
            "odm_texturing/odm_textured_model_geo.glb",
            "odm_georeferencing/pc_classify_done.txt",
            "odm_dem/dtm.tif",
            "dsm_tiles/1/1/1.png",
            "dtm_tiles/1/1/1.png",
            "orthophoto_tiles/1/1/1.png",
        ]}
        for rerun in [[], ["--rerun-from", "odm_georeferencing"]]:
            with self.subTest(rerun=rerun):
                project = self.project()
                copies = project + "-copies"
                engine = self.Engine(project)
                self.start(engine, "--optimize-disk-space", "--dsm", "--dtm", "--tiles")
                for path, content in earlier.items():
                    os.makedirs(os.path.dirname(os.path.join(project, path)), exist_ok=True)
                    with open(os.path.join(project, path), "wb") as f:
                        f.write(content)
                for path in expected:
                    if path.startswith(("odm_dem", "odm_orthophoto")):
                        with open(os.path.join(project, path), "w") as f:
                            f.write("old")

                self.start(engine, "--optimize-disk-space", "--dsm", "--copy-to", copies, *rerun)
                self.assertEqual(engine.work[0], "detect_features")
                self.assertSameTree(project, {**expected, **earlier})
                self.assertCopied(copies, project)

    def test_kill_with_a_changed_option_after_the_disk_space_option(self):
        from resume_engine import relative_image_list
        source = self.project()
        self.start(self.Engine(source, before_start=relative_image_list), "--optimize-disk-space")
        self.kill_everywhere("--optimize-disk-space", "--mesh-size", "1000", source=source, step=3,
                             before_start=relative_image_list)

    def test_end_with_and_the_disk_space_option(self):
        reference = self.project()
        engine = self.Engine(reference)
        self.start(engine, "--optimize-disk-space")
        everything, expected = engine.work, self.tree(reference)
        for stage in config.processopts[config.processopts.index("opensfm"):-1]:
            with self.subTest(end_with=stage):
                project = self.project()
                engine = self.Engine(project)
                self.start(engine, "--optimize-disk-space", "--end-with", stage)
                done = engine.work
                self.start(engine, "--optimize-disk-space")
                self.assertEqual(done + engine.work, everything)
                self.assertSameTree(project, expected)

    def test_rerun_after_the_disk_space_option(self):
        project = self.project()
        engine = self.Engine(project)
        self.start(engine, "--optimize-disk-space")
        everything, files = engine.work, set(self.tree(project))
        meshing = everything.index("odm_meshing")

        self.start(engine, "--optimize-disk-space", "--rerun", "odm_dem")
        self.assertEqual(engine.work, ["odm_dem"])
        self.start(engine, "--optimize-disk-space", "--rerun-from", "odm_meshing")
        self.assertEqual(engine.work, everything)
        # The results of the other stages stay
        self.start(engine, "--optimize-disk-space", "--rerun", "odm_meshing")
        self.assertEqual(engine.work, everything[:meshing + 1])
        self.assertLessEqual(files, set(self.tree(project)))

    def test_report_after_the_disk_space_option(self):
        reference = self.project()
        engine = self.Engine(reference)
        self.start(engine, "--optimize-disk-space")

        project = self.project()
        again = self.Engine(project)
        self.start(again, "--optimize-disk-space", "--skip-report")
        self.start(again, "--optimize-disk-space")
        self.assertEqual(again.work, engine.work)
        self.assertSameTree(project, self.tree(reference))

    def test_rerun_keeps_its_meaning(self):
        project = self.project()
        engine = self.Engine(project)
        self.start(engine)
        everything = list(engine.work)

        self.start(engine, "--rerun", "odm_dem")
        self.assertEqual(engine.work, ["odm_dem"])
        self.start(engine, "--rerun-from", "odm_orthophoto")
        self.assertEqual(engine.work, ["odm_orthophoto", "odm_report", "odm_postprocess"])
        self.start(engine, "--rerun-all")
        self.assertEqual(engine.work, everything)
        self.start(engine)
        self.assertEqual(engine.work, [])

        # The stages after it stay, also when the same command starts again
        self.kill_during(engine, "odm_dem", "--rerun", "odm_dem")
        self.start(engine, "--rerun", "odm_dem")
        self.assertEqual(engine.work, ["odm_dem"])
        self.start(engine)
        self.assertEqual(engine.work, [])

        # Another command runs the stages after it too
        self.kill_during(engine, "odm_dem", "--rerun", "odm_dem")
        self.start(engine)
        self.assertEqual(engine.work, ["odm_dem", "odm_orthophoto", "odm_report", "odm_postprocess"])

    def test_project_of_an_older_version(self):
        # An older version left files and no journal. They are taken as they are.
        reference = self.project()
        engine = self.Engine(reference)
        self.start(engine)
        expected = self.tree(reference)

        project = self.project()
        engine = self.Engine(project)
        self.kill_during(engine, "odm_meshing")
        os.remove(os.path.join(project, FILENAME))
        shutil.rmtree(os.path.join(project, "odm_meshing"))
        self.start(engine)
        self.assertEqual(engine.work[0], "odm_meshing")
        self.assertSameTree(project, expected)

    def test_non_tiff_in_opensfm_image_list_is_discarded(self):
        from PIL import Image

        def add_tiff(project):
            Image.new("RGB", (64, 48), (10, 20, 30)).save(os.path.join(project, "images", "good.tif"), format="TIFF")

        def plant_bad_tiff(project, name, in_database, in_image_list=True):
            path = os.path.join(project, "images", name)
            Image.new("RGB", (64, 48), (10, 20, 30)).save(path, format="PNG")
            record_path = os.path.join(project, IMAGE_FILES)
            record = json.loads(self.read(record_path))
            record["files"][name] = os.path.getsize(path)
            with open(record_path, "w") as f:
                json.dump(record, f)
            if in_database:
                db_path = os.path.join(project, "images.json")
                entries = json.loads(self.read(db_path))
                template = next(entry for entry in entries if entry["filename"] == "good.tif")
                entries.append(dict(template, filename=name))
                with open(db_path, "w") as f:
                    json.dump(entries, f)
            if in_image_list:
                list_path = os.path.join(project, "opensfm", "image_list.txt")
                entry = os.path.join(os.path.realpath(project), "images", name) if in_database else os.path.join("..", "images", name)
                with open(list_path, "a") as f:
                    f.write(entry + "\n")

        def mark_stale_outputs(project):
            cameras_path = os.path.join(project, "cameras.json")
            openmvs_path = os.path.join(project, "opensfm", "undistorted", "openmvs", "scene_dense_dense_filtered.ply")
            with open(cameras_path, "w") as f:
                json.dump({"stale": {}}, f)
            with open(openmvs_path, "w") as f:
                f.write("stale")
            return cameras_path, openmvs_path

        # Stopped after OpenSfM setup, with the non-TIFF in both images.json and image_list.txt
        project = self.project()
        add_tiff(project)
        engine = self.Engine(project, fail_at="detect_features")
        self.assertNotEqual(engine.start(), 0)
        os.remove(os.path.join(project, FILENAME))
        plant_bad_tiff(project, "fake.tif", in_database=True)
        engine.fail_at = None
        self.start(engine)
        self.assertIn("detect_features", engine.work)
        self.assertNotIn("fake.tif", self.read(os.path.join(project, "opensfm", "image_list.txt")))
        self.assertIn("good.tif", self.read(os.path.join(project, "opensfm", "image_list.txt")))
        self.assertNotIn("fake.tif.features", os.listdir(os.path.join(project, "opensfm", "features")))
        self.assertIn("good.tif.features", os.listdir(os.path.join(project, "opensfm", "features")))
        self.assertNotIn("fake.tif.tif", os.listdir(os.path.join(project, "opensfm", "undistorted", "images")))
        self.assertIn("good.tif.tif", os.listdir(os.path.join(project, "opensfm", "undistorted", "images")))
        self.assertIn("fake.tif will not be used: its name ends in .tif, but the file is not a TIFF", engine.log)

        # Older project without a journal, cached cameras.json and dense model,
        # and a relative path in image_list.txt only
        project = self.project()
        add_tiff(project)
        engine = self.Engine(project, fail_at="odm_meshing")
        self.assertNotEqual(engine.start(), 0)
        os.remove(os.path.join(project, FILENAME))
        cameras_path, openmvs_path = mark_stale_outputs(project)
        plant_bad_tiff(project, "extra.tif", in_database=False)
        recon_path = os.path.join(project, "opensfm", "reconstruction.json")
        recon = json.loads(self.read(recon_path))
        recon[0]["shots"]["extra.tif"] = dict(recon[0]["shots"]["good.tif"])
        with open(recon_path, "w") as f:
            json.dump(recon, f)
        os.remove(os.path.join(project, "opensfm", "undistorted", "nominal_done.txt"))
        engine.fail_at = None
        self.start(engine)
        self.assertIn("detect_features", engine.work)
        self.assertIn("openmvs", engine.work)
        self.assertNotIn("stale", self.read(cameras_path))
        self.assertNotIn("stale", self.read(openmvs_path))
        self.assertNotIn("extra.tif", self.read(os.path.join(project, "opensfm", "image_list.txt")))
        self.assertNotIn("extra.tif.features", os.listdir(os.path.join(project, "opensfm", "features")))
        self.assertNotIn("extra.tif.tif", os.listdir(os.path.join(project, "opensfm", "undistorted", "images")))
        self.assertNotIn("extra.tif", self.read(recon_path))
        self.assertIn("extra.tif will not be used: its name ends in .tif, but the file is not a TIFF", engine.log)

        # Entries in image_list.txt with leading whitespace, alternate line breaks or non-file paths
        project = self.project()
        add_tiff(project)
        engine = self.Engine(project, fail_at="export_visualsfm")
        self.assertNotEqual(engine.start(), 0)
        os.remove(os.path.join(project, FILENAME))
        space_dir = os.path.join(project, "opensfm", " ", "images")
        os.makedirs(space_dir)
        for name in ("extra.tif", "split.tif"):
            Image.new("RGB", (64, 48), (10, 20, 30)).save(os.path.join(space_dir, name), format="PNG")
        with open(os.path.join(project, "opensfm", "image_list.txt"), "a") as f:
            f.write(" /images/extra.tif\n../images/good.tif\x0c /images/split.tif\n/vsimem/missing.tif\n")
        recon_path = os.path.join(project, "opensfm", "reconstruction.json")
        recon = json.loads(self.read(recon_path))
        for name in ("extra.tif", "split.tif", "missing.tif"):
            recon[0]["shots"][name] = dict(recon[0]["shots"]["good.tif"])
        with open(recon_path, "w") as f:
            json.dump(recon, f)
        os.remove(os.path.join(project, "opensfm", "undistorted", "nominal_done.txt"))
        engine.fail_at = None
        self.start(engine)
        self.assertIn("detect_features", engine.work)
        self.assertIn("openmvs", engine.work)
        for name in ("extra.tif", "split.tif", "missing.tif"):
            self.assertNotIn(name, self.read(os.path.join(project, "opensfm", "image_list.txt")))
            self.assertNotIn(name + ".features", os.listdir(os.path.join(project, "opensfm", "features")))
            self.assertNotIn(name + ".tif", os.listdir(os.path.join(project, "opensfm", "undistorted", "images")))
            self.assertNotIn(name, self.read(recon_path))
        self.assertIn("extra.tif will not be used: its name ends in .tif, but the file is not a TIFF", engine.log)
        self.assertIn("split.tif will not be used: its name ends in .tif, but the file is not a TIFF", engine.log)
        self.assertIn("missing.tif will not be used: it is not a file", engine.log)

        # Rejected photo in a saved list when every stage is recorded as finished
        for source in ("images.json", "image_list.txt"):
            with self.subTest(source=source):
                project = self.project()
                add_tiff(project)
                engine = self.Engine(project)
                self.start(engine)
                cameras_path, openmvs_path = mark_stale_outputs(project)
                plant_bad_tiff(project, "fake.tif",
                               in_database=(source == "images.json"),
                               in_image_list=(source == "image_list.txt"))
                with open(os.path.join(project, FILENAME), "w") as f:
                    json.dump({"finished": list(config.processopts), "before": None}, f)
                self.start(engine)
                self.assertIn("detect_features", engine.work)
                self.assertIn("openmvs", engine.work)
                self.assertIn("odm_postprocess", engine.work)
                self.assertNotIn("stale", self.read(cameras_path))
                self.assertNotIn("stale", self.read(openmvs_path))
                self.assertNotIn("fake.tif", self.read(os.path.join(project, "images.json")))
                self.assertNotIn("fake.tif", self.read(os.path.join(project, "opensfm", "image_list.txt")))
                self.assertNotIn("fake.tif.features", os.listdir(os.path.join(project, "opensfm", "features")))
                self.assertNotIn("fake.tif.tif", os.listdir(os.path.join(project, "opensfm", "undistorted", "images")))
                self.assertIn("fake.tif will not be used: its name ends in .tif, but the file is not a TIFF", engine.log)

        # Project without split history that splits on this run still checks image_list.txt
        project = self.project()
        engine = self.Engine(project)
        self.start(engine)
        with open(os.path.join(project, "image_groups.txt"), "w") as f:
            f.write("img_0.jpg 0\nimg_1.jpg 0\nimg_2.jpg 1\nimg_3.jpg 1\n")
        plant_bad_tiff(project, "fake.tif", in_database=False, in_image_list=True)
        with open(os.path.join(project, "opensfm", "image_list.txt"), "a") as f:
            f.write("/vsimem/missing.tif\n")
        self.start(engine, "--rerun", "opensfm")
        self.assertIn("create_submodels", engine.work)
        self.assertNotIn("fake.tif", self.read(os.path.join(project, "opensfm", "image_list.txt")))
        self.assertNotIn("missing.tif", self.read(os.path.join(project, "opensfm", "image_list.txt")))
        self.assertIn("fake.tif will not be used: its name ends in .tif, but the file is not a TIFF", engine.log)
        self.assertIn("missing.tif will not be used: it is not a file", engine.log)

        # Existing OpenSfM state whose TIFF photo is a real TIFF is kept as it is
        project = self.project()
        add_tiff(project)
        engine = self.Engine(project, fail_at="export_visualsfm")
        self.assertNotEqual(engine.start(), 0)
        os.remove(os.path.join(project, FILENAME))
        engine.fail_at = None
        self.start(engine)
        self.assertNotIn("detect_features", engine.work)
        self.assertNotIn("reconstruct", engine.work)
        self.assertIn("good.tif.features", os.listdir(os.path.join(project, "opensfm", "features")))

    def test_non_tiff_in_submodel_saved_list(self):
        from PIL import Image
        import piexif

        def add_geotagged_tiff(project, name="good.tif"):
            gps = {
                piexif.GPSIFD.GPSLatitudeRef: "N",
                piexif.GPSIFD.GPSLatitude: ((45, 1), (0, 1), (400, 100)),
                piexif.GPSIFD.GPSLongitudeRef: "E",
                piexif.GPSIFD.GPSLongitude: ((9, 1), (0, 1), (400, 100)),
                piexif.GPSIFD.GPSAltitudeRef: 0,
                piexif.GPSIFD.GPSAltitude: (100, 1),
            }
            exif = piexif.dump({
                "0th": {piexif.ImageIFD.Make: "Test", piexif.ImageIFD.Model: "Camera"},
                "Exif": {piexif.ExifIFD.DateTimeOriginal: "2026:01:01 10:00:04",
                         piexif.ExifIFD.FocalLength: (10, 1),
                         piexif.ExifIFD.FocalLengthIn35mmFilm: 24},
                "GPS": gps})
            Image.new("RGB", (64, 48), (10, 20, 30)).save(os.path.join(project, "images", name), format="TIFF", exif=exif)

        def plant_submodel_bad_tiff(submodel, name="fake.tif", in_database=False):
            path = os.path.join(submodel, "images", name)
            Image.new("RGB", (64, 48), (10, 20, 30)).save(path, format="PNG")
            list_path = os.path.join(submodel, "opensfm", "image_list.txt")
            with open(list_path, "a") as f:
                f.write("\n" + os.path.join("..", "images", name) + "\n")
            recon_path = os.path.join(submodel, "opensfm", "reconstruction.json")
            recon = json.loads(self.read(recon_path))
            shot = next(iter(recon[0]["shots"].values()))
            recon[0]["shots"][name] = dict(shot)
            with open(recon_path, "w") as f:
                json.dump(recon, f)
            if in_database:
                db_path = os.path.join(submodel, "images.json")
                entries = json.loads(self.read(db_path))
                entries.append(dict(entries[0], filename=name))
                with open(db_path, "w") as f:
                    json.dump(entries, f)

        # Local split submodel started directly with a PNG named as a TIFF in its saved list and reconstruction
        project = self.project()
        self.start(self.Engine(project), "--split", "3")
        submodel = os.path.join(project, "submodels", "submodel_0000")
        plant_submodel_bad_tiff(submodel, in_database=True)
        os.remove(os.path.join(submodel, "opensfm", "undistorted", "nominal_done.txt"))
        engine = self.Engine(submodel)
        self.assertNotEqual(engine.start(), 0)
        self.assertEqual(engine.work, [])
        self.assertIn("fake.tif will not be used: its name ends in .tif, but the file is not a TIFF", engine.log)
        self.assertIn("Run the parent job again to rebuild the submodels", engine.log)
        self.assertNotIn("fake.tif.tif", os.listdir(os.path.join(submodel, "opensfm", "undistorted", "images")))

        # Submodel on another machine with a PNG named as a TIFF in its saved list
        for marker in ("features/empty", "split_merge_stop_at_reconstruction.txt"):
            with self.subTest(marker=marker):
                remote_submodel = self.submodel_on_another_machine()
                if marker == "split_merge_stop_at_reconstruction.txt":
                    os.remove(os.path.join(remote_submodel, "opensfm", "features", "empty"))
                    open(os.path.join(remote_submodel, "opensfm", marker), "w").close()
                bad_path = os.path.join(remote_submodel, "images", "fake.tif")
                Image.new("RGB", (64, 48), (10, 20, 30)).save(bad_path, format="PNG")
                with open(os.path.join(remote_submodel, "opensfm", "image_list.txt"), "w") as f:
                    f.write("../images/img_0.jpg\n../images/fake.tif\n")
                engine = self.Engine(remote_submodel)
                self.assertNotEqual(engine.start("--skip-report"), 0)
                self.assertEqual(engine.work, [])
                self.assertIn("fake.tif will not be used: its name ends in .tif, but the file is not a TIFF", engine.log)
                self.assertIn("Run the parent job again to rebuild the submodels", engine.log)

        # Split parent restarted when a submodel has a PNG named as a TIFF in its saved list and reconstruction
        project = self.project()
        self.start(self.Engine(project), "--split", "3")
        submodel = os.path.join(project, "submodels", "submodel_0000")
        plant_submodel_bad_tiff(submodel, in_database=True)
        ortho_path = os.path.join(project, "odm_orthophoto", "odm_orthophoto.tif")
        with open(ortho_path, "w") as f:
            f.write("stale")
        engine = self.Engine(project)
        self.start(engine, "--split", "3")
        self.assertIn("detect_features", engine.work)
        self.assertIn("merge", engine.work)
        self.assertNotIn("stale", self.read(ortho_path))
        self.assertNotIn("fake.tif", self.read(os.path.join(submodel, "opensfm", "image_list.txt")))
        self.assertNotIn("fake.tif", self.read(os.path.join(submodel, "opensfm", "reconstruction.json")))
        self.assertNotIn("fake.tif.tif", os.listdir(os.path.join(submodel, "opensfm", "undistorted", "images")))
        self.assertIn("fake.tif will not be used: its name ends in .tif, but the file is not a TIFF", engine.log)

        # Split project whose TIFF photo is a real TIFF restarts without recomputing
        project = self.project()
        add_geotagged_tiff(project)
        engine = self.Engine(project)
        self.start(engine, "--split", "3")
        self.assertIn("good.tif", self.read(os.path.join(project, "submodels", "submodel_0000", "opensfm", "image_list.txt")))
        self.start(engine, "--split", "3")
        self.assertEqual(engine.work, [])

    def test_unreadable_saved_photo_lists(self):
        import re

        def write_invalid_bytes(path):
            with open(path, "wb") as f:
                f.write(b"\xff\xfe")

        def assert_read_error(log_text, filename):
            lines = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in log_text.splitlines()]
            matched = [line for line in lines if line.startswith("[ERROR] Cannot read saved photo list ") and filename in line]
            self.assertTrue(matched, log_text[-2000:])

        # Standalone project: unreadable images.json (used stops, replaced succeeds)
        project = self.project()
        engine = self.Engine(project)
        self.start(engine)
        db_path = os.path.join(project, "images.json")
        write_invalid_bytes(db_path)
        self.assertNotEqual(engine.start("--rerun", "opensfm"), 0)
        self.assertEqual(engine.work, [])
        assert_read_error(engine.log, "images.json")
        self.start(engine, "--rerun", "dataset")
        self.assertTrue(json.loads(self.read(db_path)))

        # Standalone project: unreadable opensfm/image_list.txt (replaced succeeds, including empty submodels/)
        for with_empty_submodels in (False, True):
            with self.subTest(case="standalone_list_replaced", empty_submodels=with_empty_submodels):
                project = self.project()
                engine = self.Engine(project)
                self.start(engine)
                if with_empty_submodels:
                    os.makedirs(os.path.join(project, "submodels"))
                list_path = os.path.join(project, "opensfm", "image_list.txt")
                write_invalid_bytes(list_path)
                self.start(engine, "--rerun", "opensfm")
                self.assertIn("Cannot read saved photo list", engine.log)
                self.assertIn("image_list.txt", engine.log)
                self.assertIn("detect_features", engine.work)
                self.assertIn("img_0.jpg", self.read(list_path))

        # Standalone project: unreadable or empty opensfm/image_list.txt when a stage reads it
        project = self.project()
        engine = self.Engine(project, fail_at="undistort")
        self.assertNotEqual(engine.start(), 0)
        list_path = os.path.join(project, "opensfm", "image_list.txt")
        engine.fail_at = None
        for payload in (b"\xff\xfe", b"", b"\n  \t\r\n"):
            with self.subTest(case="standalone_list_used", payload=payload):
                with open(list_path, "wb") as f:
                    f.write(payload)
                self.assertNotEqual(engine.start(), 0)
                self.assertNotIn("undistort", engine.work)
                assert_read_error(engine.log, "image_list.txt")
        self.start(engine, "--rerun", "opensfm")
        self.assertIn("Cannot read saved photo list", engine.log)
        self.assertIn("image_list.txt", engine.log)
        self.assertIn("detect_features", engine.work)
        self.assertIn("img_0.jpg", self.read(list_path))

        # Submodel started directly: unreadable images.json (used stops, replaced succeeds)
        project = self.project()
        self.start(self.Engine(project), "--split", "3")
        submodel = os.path.join(project, "submodels", "submodel_0000")
        sub_db_path = os.path.join(submodel, "images.json")
        write_invalid_bytes(sub_db_path)
        sub_engine = self.Engine(submodel)
        self.assertNotEqual(sub_engine.start(), 0)
        self.assertEqual(sub_engine.work, [])
        assert_read_error(sub_engine.log, "images.json")
        self.start(sub_engine, "--rerun", "dataset")
        self.assertTrue(json.loads(self.read(sub_db_path)))

        # Submodel started directly: unreadable opensfm/image_list.txt (replaced succeeds)
        sub_list_path = os.path.join(submodel, "opensfm", "image_list.txt")
        write_invalid_bytes(sub_list_path)
        self.start(sub_engine, "--rerun", "opensfm")
        self.assertIn("Cannot read saved photo list", sub_engine.log)
        self.assertIn("image_list.txt", sub_engine.log)
        self.assertIn("detect_features:submodel_0000", sub_engine.work)
        self.assertIn("img_", self.read(sub_list_path))

        # Submodel started directly: unreadable opensfm/image_list.txt when a stage reads it
        project = self.project()
        self.assertNotEqual(self.Engine(project, fail_at="undistort").start("--split", "3"), 0)
        submodel = os.path.join(project, "submodels", "submodel_0000")
        sub_list_path = os.path.join(submodel, "opensfm", "image_list.txt")
        write_invalid_bytes(sub_list_path)
        sub_engine = self.Engine(submodel)
        self.assertNotEqual(sub_engine.start(), 0)
        self.assertNotIn("undistort", sub_engine.work)
        assert_read_error(sub_engine.log, "image_list.txt")

    def test_failed_split_continues_with_the_finished_submodels(self):
        options = ["--split", "3"]
        reference = self.project()
        self.start(self.Engine(reference), *options)

        project = self.project()
        engine = self.Engine(project, fail_at="odm_orthophoto:submodel_0001")
        self.assertNotEqual(engine.start(*options), 0)
        engine.fail_at = None
        self.start(engine, *options)
        self.assertEqual(engine.work, ["odm_orthophoto:submodel_0001", "odm_report:submodel_0001",
                                       "odm_postprocess:submodel_0001", "merge", "odm_postprocess"])
        self.assertSameTree(project, self.tree(reference))


    def corrections(self, engine):
        return [w for w in engine.work if w.startswith("correct_rolling_shutter")]

    def test_each_submodel_corrects_features_of_its_own(self):
        project = self.project()
        engine = self.Engine(project, fail_at="correct_rolling_shutter:submodel_0001")
        options = ["--split", "3", "--rolling-shutter"]
        self.assertNotEqual(engine.start(*options), 0)
        engine.fail_at = None
        # The features of the job are as they were, so only this submodel starts over
        self.start(engine, *options)
        self.assertNotIn("detect_features", engine.work)
        self.assertEqual(self.corrections(engine), ["correct_rolling_shutter:submodel_0001"])

        def corrected(*folder):
            folder = os.path.join(project, *folder, "opensfm", "features")
            return {f: self.read(os.path.join(folder, f)).count("corrected") for f in os.listdir(folder)}

        images = ["img_%d.jpg.features" % i for i in range(4)]
        self.assertEqual(corrected(), dict.fromkeys(images, 0))
        self.assertEqual(corrected("submodels", "submodel_0000"), dict.fromkeys(images[:3], 1))
        self.assertEqual(corrected("submodels", "submodel_0001"), dict.fromkeys(images[1:], 1))

    def split_with_a_cluster(self, *options, **remote):
        """
        Run a split job whose submodels are processed here or on a cluster node
        :return the engine and the merged orthophoto
        """
        from resume_engine import cluster
        project = self.project()
        engine = self.Engine(project, before_start=lambda: cluster(**remote))
        with mock.patch.dict(os.environ, {"AIDM_ALLOWED_CLUSTER_HOSTS": "node.example.com"}):
            self.start(engine, "--split", "3", "--sm-cluster", "http://node.example.com", *options)
        return engine, self.read(os.path.join(project, "odm_orthophoto", "odm_orthophoto.tif"))

    def test_each_submodel_of_a_cluster_is_corrected_once(self):
        both = ["submodel_0000", "submodel_0001"]
        _, expected = self.split_with_a_cluster("--rolling-shutter")
        for remote in [{"remote_reconstruction": both}, {"remote_toolchain": both},
                       {"remote_reconstruction": both, "remote_toolchain": both}]:
            with self.subTest(**remote):
                engine, result = self.split_with_a_cluster("--rolling-shutter", **remote)
                self.assertEqual(len(self.corrections(engine)), 2, engine.work)
                self.assertEqual(result, expected)

    def test_disk_space_option_keeps_a_submodel_on_another_machine_in_the_merge(self):
        _, expected = self.split_with_a_cluster()
        _, result = self.split_with_a_cluster("--optimize-disk-space", remote_toolchain=["submodel_0001"])
        self.assertEqual(result, expected)


@unittest.skipIf(sys.platform == "win32", "needs os.fork")
class TestChangedImages(EngineTest):
    """The images of a project change between two starts"""

    def image(self, project, name, width=64):
        from resume_engine import make_image
        make_image(os.path.join(project, "images", name), 9, width)

    def remove(self, project, *names):
        for name in names:
            os.remove(os.path.join(project, "images", name))

    def change(self, project):
        """One image comes, one goes, one is replaced"""
        self.image(project, "new.jpg")
        self.remove(project, "img_1.jpg")
        self.image(project, "img_2.jpg", width=128)

    def finished(self, *options, prepare=None, before_start=None):
        """A project whose run ended well, and its engine"""
        project = self.project()
        if prepare is not None:
            prepare(project)
        engine = self.Engine(project, before_start=before_start)
        self.start(engine, *options)
        self.everything = list(engine.work)
        self.assertIn("detect_features", self.everything)
        return project, engine

    def assertLikeNew(self, project, *options, before_start=None, message=""):
        """The project is like one that never had other images"""
        path = self.project()
        shutil.rmtree(os.path.join(path, "images"))
        shutil.copytree(os.path.join(project, "images"), os.path.join(path, "images"),
                        ignore=shutil.ignore_patterns("frames.json", "*_mask.png", "video_?_*_*.jpg"))
        self.start(self.Engine(path, before_start=before_start), *options)
        self.assertSameTree(project, self.tree(path), message)
        images = [sorted(os.listdir(os.path.join(p, "images"))) for p in [project, path]]
        self.assertEqual(*images, message)

    def test_each_change_runs_everything_again(self):
        for change, text in [
            (lambda p: self.image(p, "new.jpg"), "1 added (new.jpg)"),
            (lambda p: self.remove(p, "img_1.jpg"), "1 removed (img_1.jpg)"),
            (lambda p: self.image(p, "img_2.jpg", width=128), "1 replaced (img_2.jpg)"),
            (self.change, "1 added (new.jpg), 1 removed (img_1.jpg), 1 replaced (img_2.jpg)"),
        ]:
            with self.subTest(change=text):
                project, engine = self.finished()
                change(project)
                self.start(engine)
                self.assertEqual(engine.work, self.everything)
                self.assertIn("The images changed since the last run: " + text + "\n",
                              engine.log.replace("\033[0m", ""))
                self.assertLikeNew(project)
                self.start(engine)
                self.assertEqual(engine.work, [])
                self.assertNotIn("images changed", engine.log)

    def test_changed_image_and_changed_option(self):
        project, engine = self.finished()
        self.change(project)
        self.start(engine, "--mesh-size", "1000")
        self.assertEqual(engine.work, self.everything)
        self.assertLikeNew(project, "--mesh-size", "1000")

    def test_changed_images_of_a_split_job(self):
        project, engine = self.finished("--split", "2")
        self.change(project)
        self.start(engine, "--split", "2")
        self.assertEqual(engine.work, self.everything)
        self.assertLikeNew(project, "--split", "2")
        self.start(engine, "--split", "2")
        self.assertEqual(engine.work, [])

    def test_damaged_image_is_not_a_new_one(self):
        def damage(project):
            open(os.path.join(project, "images", "damaged.jpg"), "w").close()

        project, engine = self.finished(prepare=damage)
        self.assertIn("damaged.jpg seems corrupted", engine.log)
        self.start(engine)
        self.assertEqual(engine.work, [])

        self.image(project, "damaged.jpg")
        self.start(engine)
        self.assertEqual(engine.work, self.everything)
        self.assertLikeNew(project)

    def with_videos(self, project):
        for name, frames in [("video_a.mp4", 2), ("video_b.MP4", 3)]:
            with open(os.path.join(project, "images", name), "w") as f:
                f.write(str(frames))

    def test_masks_and_frames_of_the_engine_are_not_new_images(self):
        from resume_engine import masks_and_frames
        project, engine = self.finished("--bg-removal", prepare=self.with_videos, before_start=masks_and_frames)
        images = os.listdir(os.path.join(project, "images"))
        self.assertIn("video_b_2_6.jpg", images)
        self.assertIn("video_b_2_6_mask.png", images)
        self.assertIn("img_0_mask.png", images)
        self.start(engine, "--bg-removal")
        self.assertEqual(engine.work, [])
        self.assertNotIn("images changed", engine.log)

    def test_masks_of_replaced_images(self):
        from resume_engine import masks_and_frames

        def own_mask(project, content="mask of the user"):
            with open(os.path.join(project, "images", "img_0_mask.png"), "w") as f:
                f.write(content)

        def mask(name):
            return self.read(os.path.join(project, "images", name + "_mask.png"))

        project, engine = self.finished("--bg-removal", prepare=own_mask, before_start=masks_and_frames)
        old = {n: mask(n) for n in ["img_1", "img_2", "img_3"]}
        for i in range(3):
            self.image(project, "img_%d.jpg" % i, width=1280)
        # The user replaces the mask that the engine made as well
        with open(os.path.join(project, "images", "img_1_mask.png"), "w") as f:
            f.write("another mask of the user")
        self.start(engine, "--bg-removal")
        self.assertEqual(mask("img_0"), "mask of the user")
        self.assertEqual(mask("img_1"), "another mask of the user")
        self.assertNotEqual(mask("img_2"), old["img_2"])
        self.assertEqual(mask("img_3"), old["img_3"])

        # Still known as a mask of the user
        self.image(project, "img_1.jpg", width=640)
        self.start(engine, "--bg-removal")
        self.assertEqual(mask("img_1"), "another mask of the user")

    def test_changed_videos(self):
        from resume_engine import masks_and_frames
        options = {"before_start": masks_and_frames}

        project, engine = self.finished("--bg-removal", prepare=self.with_videos, **options)
        with open(os.path.join(project, "images", "video_b.MP4"), "w") as f:
            f.write("12")
        self.start(engine, "--bg-removal")
        self.assertIn("1 replaced (video_b.MP4)", engine.log)
        self.assertLikeNew(project, "--bg-removal", **options)

        self.remove(project, "video_a.mp4")
        self.start(engine, "--bg-removal")
        self.assertLikeNew(project, "--bg-removal", **options)
        self.remove(project, "video_b.MP4")
        self.start(engine, "--bg-removal")
        self.assertNotIn("frames.json", os.listdir(os.path.join(project, "images")))
        self.assertLikeNew(project, "--bg-removal", **options)

    def test_unusable_frames_list_is_like_no_list(self):
        from resume_engine import masks_and_frames

        for content in ["{}", "[1]", '["folder/video_a_0_0.jpg"]']:
            def prepare(project):
                self.with_videos(project)
                with open(os.path.join(project, "images", "frames.json"), "w") as f:
                    f.write(content)

            with self.subTest(content=content):
                project, _ = self.finished(prepare=prepare, before_start=masks_and_frames)
                self.assertIn("video_a_0_0.jpg", os.listdir(os.path.join(project, "images")))
                self.assertLikeNew(project, before_start=masks_and_frames)

    def test_frames_without_their_only_video_are_kept(self):
        from resume_engine import masks_and_frames

        def only_a_video(project):
            self.remove(project, *os.listdir(os.path.join(project, "images")))
            self.with_videos(project)

        project, engine = self.finished(prepare=only_a_video, before_start=masks_and_frames)
        self.remove(project, "video_a.mp4", "video_b.MP4")
        self.start(engine)
        self.assertEqual(engine.work, [])
        self.assertIn("video_a_0_0.jpg", os.listdir(os.path.join(project, "images")))

    def test_kill_with_changed_images(self):
        from resume_engine import masks_and_frames
        source, _ = self.finished(prepare=self.with_videos, before_start=masks_and_frames)
        self.change(source)
        self.remove(source, "video_a.mp4")
        with open(os.path.join(source, "images", "video_b.MP4"), "w") as f:
            f.write("12")

        self.kill_everywhere(source=source, before_start=masks_and_frames)

    def test_kill_while_masks_are_replaced(self):
        from resume_engine import masks_and_frames
        options = ["--bg-removal", "--end-with", "dataset"]

        def files(project):
            return {f: self.read(os.path.join(project, "images", f))
                    for f in os.listdir(os.path.join(project, "images")) if f.endswith("_mask.png")}

        source, _ = self.finished("--bg-removal", prepare=self.with_videos, before_start=masks_and_frames)
        self.change(source)
        self.remove(source, "video_a.mp4")
        reference = self.project(source)
        engine = self.Engine(reference, before_start=masks_and_frames)
        self.start(engine, *options)
        self.assertNotEqual(files(reference)["img_2_mask.png"], files(source)["img_2_mask.png"])
        self.assertNotIn("img_1_mask.png", files(reference))

        for n in range(1, engine.operations, 3):
            with self.subTest(killed_after=n):
                project = self.project(source)
                engine = self.Engine(project, before_start=masks_and_frames)
                self.start(engine, *options, code=KILLED, kill_at=n)
                self.start(engine, *options)
                self.assertEqual(files(project), files(reference))
                shutil.rmtree(os.path.dirname(project))

    def test_changed_images_after_a_stop(self):
        project = self.project()
        engine = self.Engine(project, fail_at="odm_dem")
        self.assertNotEqual(engine.start(), 0)
        engine.fail_at = None
        copy = self.project(project)

        self.start(engine)
        self.assertEqual(engine.work[0], "odm_dem")
        self.assertNotIn("images changed", engine.log)

        self.change(copy)
        engine = self.Engine(copy)
        self.start(engine)
        self.assertIn("detect_features", engine.work)
        self.assertLikeNew(copy)

    def test_rerun_does_what_was_asked_and_warns(self):
        warning = "[WARNING] The images changed since the last run: 1 added (new.jpg)"
        others = "[WARNING] Only the stages that you asked for run again"
        for options, work in [
            (["--rerun", "odm_dem"], ["odm_dem"]),
            (["--rerun-from", "odm_orthophoto"], ["odm_orthophoto", "odm_report", "odm_postprocess"]),
            (["--rerun", "dataset"], []),
            (["--rerun-from", "dataset", "--end-with", "dataset"], []),
        ]:
            with self.subTest(options=options):
                project, engine = self.finished()
                self.image(project, "new.jpg")
                self.start(engine, *options)
                self.assertEqual(engine.work, work)
                self.assertIn(warning, engine.log)
                self.assertIn(others, engine.log)
                # The change is not forgotten
                self.start(engine)
                self.assertEqual(engine.work, self.everything)
                self.assertLikeNew(project)

        for options in [["--rerun-all"], ["--rerun-from", "dataset"]]:
            with self.subTest(options=options):
                project, engine = self.finished()
                self.image(project, "new.jpg")
                self.start(engine, *options)
                self.assertEqual(engine.work, self.everything)
                self.assertIn(warning, engine.log)
                self.assertNotIn(others, engine.log)
                self.assertLikeNew(project)
                self.start(engine)
                self.assertEqual(engine.work, [])

    def test_end_with_leaves_no_results_of_the_old_images(self):
        for stage in ["dataset", "opensfm", "odm_dem"]:
            with self.subTest(end_with=stage):
                project, engine = self.finished()
                self.change(project)
                self.start(engine, "--end-with", stage)
                done = engine.work
                self.assertNotIn("odm_orthophoto", done)
                self.assertFalse(os.path.exists(os.path.join(project, "odm_orthophoto", "odm_orthophoto.tif")))
                self.start(engine, "--end-with", stage)
                self.assertEqual(engine.work, [])
                self.start(engine)
                self.assertEqual(done + engine.work, self.everything)
                self.assertLikeNew(project)

    def test_project_without_its_images(self):
        for delete_folder in [True, False]:
            with self.subTest(delete_folder=delete_folder):
                project, engine = self.finished()
                images = os.path.join(project, "images")
                shutil.move(images, project + "-images")
                if not delete_folder:
                    os.mkdir(images)
                self.start(engine)
                self.assertEqual(engine.work, [])
                self.start(engine, "--rerun-from", "odm_dem")
                self.assertEqual(engine.work[0], "odm_dem")
                self.assertNotIn("images changed", engine.log)

                # An older version left no record, and there is nothing to record
                os.remove(os.path.join(project, IMAGE_FILES))
                self.start(engine)
                self.assertNotIn(IMAGE_FILES, os.listdir(project))

                # The same images are back
                shutil.rmtree(images, ignore_errors=True)
                shutil.move(project + "-images", images)
                self.start(engine)
                self.assertEqual(engine.work, [])

    def test_project_of_an_older_version(self):
        project, engine = self.finished()
        os.remove(os.path.join(project, IMAGE_FILES))
        self.change(project)

        # A kill in this start does not count as a stopped stage
        for n in range(1, 30):
            copy = self.project(project)
            killed = self.Engine(copy)
            killed.start(kill_at=n)
            self.start(killed)
            self.assertEqual(killed.work, [], "killed after %d" % n)
            shutil.rmtree(os.path.dirname(copy))

        self.start(engine)
        self.assertEqual(engine.work, [])
        self.assertNotIn("images changed", engine.log)
        self.image(project, "newer.jpg")
        self.start(engine)
        self.assertEqual(engine.work, self.everything)
        self.assertIn("1 added (newer.jpg)", engine.log)

    def test_submodel_on_another_machine_does_not_compare(self):
        project = self.submodel_on_another_machine()
        engine = self.Engine(project)
        self.start(engine, "--skip-report")
        self.image(project, "new.jpg")
        self.start(engine, "--skip-report")
        self.assertEqual(engine.work, [])
        self.assertNotIn("images changed", engine.log)


class TestJournal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_unreadable_journal_trusts_nothing(self):
        with open(os.path.join(self.tmp, FILENAME), "w") as f:
            f.write('{"stage": "ope')
        journal = RunJournal(self.tmp, config.processopts)
        journal.start(config.config(["--project-path", self.tmp, "project"]))
        self.assertEqual(journal.stale, config.processopts)

    def test_time_of_the_results_that_a_start_takes_over(self):
        args = config.config(["--project-path", self.tmp, "project"])

        def start():
            journal = RunJournal(self.tmp, config.processopts)
            journal.start(args)
            return journal

        with mock.patch("modules.journal.time.monotonic") as clock:
            clock.return_value = 0
            journal = start()
            self.assertEqual(journal.earlier_seconds, {})
            journal.begin("dataset")
            clock.return_value = 10
            journal.finish("dataset")
            journal.begin("opensfm", has_steps=True)
            clock.return_value = 40
            journal.finish_step("features")
            # Stopped here: what follows the last step is lost
            clock.return_value = 100
            journal = start()
            self.assertEqual(journal.earlier_seconds, {"dataset": 10, "opensfm": 30})
            journal.discarded()
            journal.begin("opensfm", has_steps=True)
            clock.return_value = 105
            journal.finish("opensfm")
            journal.begin("openmvs")
            clock.return_value = 200
            journal = start()
            self.assertEqual(journal.earlier_seconds, {"dataset": 10, "opensfm": 35})
            journal.run_again(["opensfm"])
            self.assertEqual(journal.earlier_seconds, {"dataset": 10})

    def test_no_cluster_token_in_the_journal(self):
        args = config.config(["--project-path", self.tmp, "project"])
        args.sm_cluster = "http://localhost:3000/?token=fake-for-tests-abc123"
        RunJournal(self.tmp, config.processopts).start(args)
        with open(os.path.join(self.tmp, FILENAME)) as f:
            self.assertNotIn("fake-for-tests", f.read())


if __name__ == "__main__":
    unittest.main()
