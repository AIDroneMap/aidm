import json
import multiprocessing
import os
import shutil
import signal
import sys
import tempfile
import unittest
from unittest import mock

from modules.journal import FILENAME, RunJournal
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


@unittest.skipIf(sys.platform == "win32", "needs os.fork")
class TestResume(unittest.TestCase):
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

    def test_kill_at_any_moment_of_a_split_job_rolling_shutter(self):
        self.kill_everywhere("--split", "3", "--rolling-shutter", step=7, no_repeat=False)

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

    def test_no_cluster_token_in_the_journal(self):
        args = config.config(["--project-path", self.tmp, "project"])
        args.sm_cluster = "http://localhost:3000/?token=fake-for-tests-abc123"
        RunJournal(self.tmp, config.processopts).start(args)
        with open(os.path.join(self.tmp, FILENAME)) as f:
            self.assertNotIn("fake-for-tests", f.read())


if __name__ == "__main__":
    unittest.main()
