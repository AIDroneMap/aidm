"""Check that OpenSfM calibrates and undistorts dual cameras.

The unit test job runs in the last published CPU image, which holds the
previous OpenSfM pin. There this test skips with a reason. The Dockerfile and
gpu.Dockerfile builds set AIDM_REQUIRE_OPENSFM_DUAL=1 so the check fails
instead of skipping where the new OpenSfM is built.
"""

import os
import tempfile
import unittest


def _load_opensfm():
    try:
        from opensfm import dataset, exif, pygeometry, types, undistort
    except ImportError as exc:
        return None, f"opensfm is not importable: {exc}"
    if not hasattr(undistort, "perspective_camera_from_dual"):
        return (
            None,
            "installed OpenSfM lacks perspective_camera_from_dual (predates c303f195)",
        )
    return (dataset, exif, pygeometry, types, undistort), None


class TestOpenSfMDualCamera(unittest.TestCase):
    def test_dual_camera_calibration_and_undistortion(self):
        mods, skip_reason = _load_opensfm()
        if mods is None:
            if os.environ.get("AIDM_REQUIRE_OPENSFM_DUAL") == "1":
                self.fail(skip_reason)
            self.skipTest(skip_reason)

        import cv2
        import numpy as np

        dataset, exif, pygeometry, types, undistort = mods

        with tempfile.TemporaryDirectory() as tmpdir:
            image_name = "shot1.jpg"
            with open(os.path.join(tmpdir, "image_list.txt"), "w", encoding="utf-8") as f:
                f.write(f"images/{image_name}\n")

            data = dataset.DataSet(tmpdir)
            udata = data.undistorted_dataset()

            metadata = {
                "camera": "dual_test_cam",
                "width": 32,
                "height": 32,
                "projection_type": "dual",
                "focal_ratio": 0.85,
            }
            camera = exif.camera_from_exif_metadata(metadata, data)
            self.assertEqual(camera.projection_type, "dual")
            self.assertAlmostEqual(camera.transition, 0.5)
            self.assertAlmostEqual(camera.focal, 0.85)
            self.assertEqual(camera.width, 32)
            self.assertEqual(camera.height, 32)

            reconstruction = types.Reconstruction()
            reconstruction.add_camera(camera)
            shot = reconstruction.create_shot(
                image_name, camera.id, pygeometry.Pose()
            )

            undistorted_shots = undistort.undistort_reconstruction(
                None, reconstruction, data, udata
            )
            self.assertIn(image_name, undistorted_shots)
            subshots = undistorted_shots[image_name]
            self.assertEqual(len(subshots), 1)
            self.assertEqual(subshots[0].camera.projection_type, "perspective")
            self.assertEqual(subshots[0].camera.id, camera.id)
            self.assertEqual(subshots[0].camera.width, 32)
            self.assertEqual(subshots[0].camera.height, 32)
            self.assertAlmostEqual(subshots[0].camera.focal, 0.85)

            loaded = udata.load_undistorted_reconstruction()
            self.assertEqual(len(loaded), 1)
            self.assertIn(camera.id, loaded[0].cameras)
            self.assertEqual(loaded[0].cameras[camera.id].projection_type, "perspective")

            source = np.full((32, 32, 3), 127, dtype=np.uint8)
            remapped = undistort.undistort_image(
                shot, subshots, source, cv2.INTER_LINEAR, 64
            )
            self.assertIn(subshots[0].id, remapped)
            self.assertEqual(remapped[subshots[0].id].shape, (32, 32, 3))
            self.assertTrue(np.any(remapped[subshots[0].id] > 0))


if __name__ == "__main__":
    unittest.main()
