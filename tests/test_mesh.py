import os
import tempfile
import unittest
from unittest import mock

from modules import mesh


class TestPoissonReconRetry(unittest.TestCase):
    def run_poisson(self, threads, first_succeeds=False, serial_succeeds=True,
                    depth=8, first_code=134, serial_code=134, exit_zero=False):
        """Run screened_poisson_reconstruction with a fake PoissonRecon.

        Returns (runs, warnings, reconstruct_called, error).
        """
        runs = []
        warnings = []
        reconstruct_called = False
        error = None

        with tempfile.TemporaryDirectory() as d:
            out_mesh = os.path.join(d, "odm_mesh.ply")
            dirty_mesh = os.path.join(d, "odm_mesh.dirty.ply")

            def fake_run(cmd, env_vars=None, **kwargs):
                nonlocal reconstruct_called
                if not env_vars or "OMP_NUM_THREADS" not in env_vars:
                    reconstruct_called = True
                    return # ReconstructMesh cleanup
                serial = "--parallel 2" in cmd
                runs.append((env_vars["OMP_NUM_THREADS"], serial))
                if (not serial and first_succeeds) or (serial and serial_succeeds):
                    open(dirty_mesh, "w").close()
                    return
                if exit_zero:
                    return
                code = serial_code if serial else first_code
                raise mesh.system.SubprocessException("Child returned %s" % code, code)

            def warning(msg):
                warnings.append(msg)

            with mock.patch.object(mesh.system, "run", side_effect=fake_run), \
                 mock.patch.object(mesh.log, "WARNING", side_effect=warning), \
                 mock.patch.object(mesh.platform, "machine", return_value="x86_64"), \
                 mock.patch.object(mesh.os, "remove"):
                try:
                    mesh.screened_poisson_reconstruction(
                        "point_cloud.ply", out_mesh, depth=depth, threads=threads
                    )
                except mesh.system.ExitException as e:
                    error = e

        return runs, warnings, reconstruct_called, error

    def test_first_try_mesh_is_used_without_retry(self):
        runs, warnings, reconstruct_called, error = self.run_poisson(
            15, first_succeeds=True, serial_succeeds=False
        )

        self.assertIsNone(error)
        self.assertEqual(runs, [(15, False)])
        self.assertEqual(warnings, [])
        self.assertTrue(reconstruct_called)

    def test_failed_run_retries_once_serially(self):
        runs, warnings, reconstruct_called, error = self.run_poisson(15)

        self.assertIsNone(error)
        self.assertEqual(runs, [(15, False), (1, True)])
        self.assertEqual(warnings, [
            "Child returned 134",
            "PoissonRecon failed with 15 threads, let's retry with 1...",
        ])
        self.assertTrue(reconstruct_called)

    def test_three_threads_retry_serially(self):
        runs, warnings, reconstruct_called, error = self.run_poisson(3)

        self.assertIsNone(error)
        self.assertEqual(runs, [(3, False), (1, True)])
        self.assertEqual(warnings, [
            "Child returned 134",
            "PoissonRecon failed with 3 threads, let's retry with 1...",
        ])
        self.assertTrue(reconstruct_called)

    def test_serial_failure_is_not_retried(self):
        runs, warnings, reconstruct_called, error = self.run_poisson(
            15, serial_succeeds=False, depth=13, first_code=134, serial_code=139
        )

        self.assertEqual(runs, [(15, False), (1, True)])
        self.assertEqual(warnings, [
            "Child returned 134",
            "PoissonRecon failed with 15 threads, let's retry with 1...",
            "Child returned 139",
        ])
        self.assertFalse(reconstruct_called)
        self.assertIsNotNone(error)
        msg = str(error)
        self.assertIn("3D mesh failed", msg)
        self.assertIn("Child returned 139", msg)
        self.assertIn("--mesh-octree-depth 13", msg)
        self.assertIn("--skip-3dmodel", msg)
        self.assertIn("--use-3dmesh", msg)
        self.assertNotIn("--fast-orthophoto", msg)

    def test_one_thread_runs_serially_once(self):
        runs, warnings, reconstruct_called, error = self.run_poisson(
            1, serial_succeeds=False, depth=13
        )

        self.assertEqual(runs, [(1, True)])
        self.assertEqual(warnings, ["Child returned 134"])
        self.assertFalse(reconstruct_called)
        self.assertIsNotNone(error)
        self.assertIn("Child returned 134", str(error))

    def test_exit_zero_without_mesh_raises(self):
        runs, warnings, reconstruct_called, error = self.run_poisson(
            15, serial_succeeds=False, depth=13, exit_zero=True
        )

        self.assertEqual(runs, [(15, False), (1, True)])
        self.assertFalse(reconstruct_called)
        self.assertIsNotNone(error)
        msg = str(error)
        self.assertIn("code 0", msg)
        self.assertIn("--mesh-octree-depth 13", msg)
        self.assertIn("--skip-3dmodel", msg)

    def test_25d_poisson_failure_message(self):
        runs = []
        reconstruct_called = False

        with tempfile.TemporaryDirectory() as d:
            out_mesh = os.path.join(d, "odm_25dmesh.ply")

            def fake_run(cmd, env_vars=None, **kwargs):
                nonlocal reconstruct_called
                if "dem2points" in cmd:
                    return
                if not env_vars or "OMP_NUM_THREADS" not in env_vars:
                    reconstruct_called = True
                    return
                runs.append((env_vars["OMP_NUM_THREADS"], "--parallel 2" in cmd))
                raise mesh.system.SubprocessException("Child returned 134", 134)

            with mock.patch.object(mesh.commands, "create_dem"), \
                 mock.patch.object(mesh.system, "run", side_effect=fake_run), \
                 mock.patch.object(mesh.log, "WARNING"), \
                 mock.patch.object(mesh.platform, "machine", return_value="x86_64"):
                with self.assertRaises(mesh.system.ExitException) as cm:
                    mesh.create_25dmesh(
                        "point_cloud.ply", out_mesh, depth=13,
                        available_cores=4, method="poisson"
                    )

        self.assertEqual(runs, [(3, False), (1, True)])
        self.assertFalse(reconstruct_called)
        msg = str(cm.exception)
        self.assertIn("2.5D mesh failed", msg)
        self.assertIn("Child returned 134", msg)
        self.assertIn("--mesh-octree-depth 13", msg)
        self.assertIn("--fast-orthophoto", msg)
        self.assertNotIn("--skip-3dmodel", msg)


if __name__ == '__main__':
    unittest.main()
