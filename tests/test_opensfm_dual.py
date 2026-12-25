"""Check the three OpenSfM repairs brought in by commit c303f195.

The unit test job runs in the last published CPU image, which holds the
previous OpenSfM pin. There these tests skip with a reason. The Dockerfile and
gpu.Dockerfile builds set AIDM_REQUIRE_OPENSFM_DUAL=1 so the checks fail
instead of skipping where the new OpenSfM is built.
"""

import os
import tempfile
import unittest


def _load_opensfm(test_case, require_attr=None):
    try:
        from opensfm import (
            dataset,
            exif,
            io,
            multiview,
            pygeometry,
            types,
            undistort,
        )
        # Import reconstruction after the modules above to avoid OpenSfM's
        # circular import through reconstruction_helpers and rig.
        from opensfm import reconstruction
    except ImportError as exc:
        reason = f"opensfm is not importable: {exc}"
        if os.environ.get("AIDM_REQUIRE_OPENSFM_DUAL") == "1":
            test_case.fail(reason)
        test_case.skipTest(reason)

    missing = []
    if not hasattr(undistort, "perspective_camera_from_dual"):
        missing.append("undistort.perspective_camera_from_dual")
    if not hasattr(io, "is_tiff"):
        missing.append("io.is_tiff")

    if missing:
        reason = (
            "installed OpenSfM predates c303f195 (missing "
            + ", ".join(missing)
            + ")"
        )
        if os.environ.get("AIDM_REQUIRE_OPENSFM_DUAL") != "1":
            test_case.skipTest(reason)
        if require_attr is not None and require_attr in missing:
            test_case.fail(reason)

    return dataset, exif, io, multiview, pygeometry, reconstruction, types, undistort


class TestOpenSfMRepairs(unittest.TestCase):
    def test_dual_camera_calibration_and_undistortion(self):
        dataset, exif, _io, _multiview, pygeometry, _recon, types, undistort = (
            _load_opensfm(self, require_attr="undistort.perspective_camera_from_dual")
        )

        import cv2
        import numpy as np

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

            rec = types.Reconstruction()
            rec.add_camera(camera)
            shot = rec.create_shot(image_name, camera.id, pygeometry.Pose())

            undistorted_shots = undistort.undistort_reconstruction(
                None, rec, data, udata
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

    def test_tiff_sniff_reads_with_tiff_reader(self):
        _dataset, _exif, io, _multiview, _pygeometry, _recon, _types, _undistort = (
            _load_opensfm(self)
        )

        import numpy as np
        import rasterio

        ramp = np.linspace(0, 1000, 16 * 16, dtype=np.uint16).reshape((16, 16))
        expected_band = np.rint(ramp.astype(np.float32) * (255.0 / 1000.0)).astype(
            np.uint8
        )
        expected = np.repeat(expected_band[:, :, np.newaxis], 3, axis=2)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "ramp.jpg")
            with rasterio.open(
                path, "w", driver="GTiff", width=16, height=16, count=1, dtype="uint16"
            ) as dst:
                dst.write(ramp, 1)

            for label, image in (
                ("io.imread", io.imread(path)),
                ("IoFilesystemDefault.imread", io.IoFilesystemDefault().imread(path)),
            ):
                with self.subTest(reader=label):
                    self.assertEqual(image.shape, (16, 16, 3))
                    self.assertEqual(image.dtype, np.uint8)
                    self.assertEqual(int(image.min()), 0)
                    self.assertEqual(int(image.max()), 255)
                    self.assertTrue(np.array_equal(image, expected))

    def test_plane_based_selects_best_motion(self):
        _dataset, _exif, _io, multiview, _pygeometry, recon, _types, _undistort = (
            _load_opensfm(self)
        )

        import cv2
        import numpy as np

        threshold = 0.01
        xs, ys = np.meshgrid(np.linspace(-2.0, 2.0, 5), np.linspace(-2.0, 2.0, 5))
        points = np.column_stack([xs.ravel(), ys.ravel(), np.full(xs.size, 5.0)])
        b1 = points / np.linalg.norm(points, axis=1, keepdims=True)

        rvec_true = np.array([0.1, -0.15, 0.05])
        t_true = np.array([1.2, 0.3, -0.4])
        R_true = cv2.Rodrigues(rvec_true)[0]
        points_2 = (R_true @ points.T).T + t_true
        b2 = points_2 / np.linalg.norm(points_2, axis=1, keepdims=True)

        x1 = multiview.euclidean(b1)
        x2 = multiview.euclidean(b2)
        H, _ = cv2.findHomography(x1, x2, cv2.RANSAC, threshold)
        motions = multiview.motion_from_plane_homography(H)
        self.assertIsNotNone(motions)
        self.assertGreater(len(motions), 1)

        counts = [
            len(
                recon._two_view_reconstruction_inliers(
                    b1, b2, R.T, -R.T.dot(t), threshold
                )
            )
            for R, t, _, _ in motions
        ]
        best = int(np.argmax(counts))
        self.assertGreater(best, 0)
        self.assertGreater(counts[best], counts[0])
        self.assertEqual(counts.count(counts[best]), 1)

        rvec, _t, inliers = recon.two_view_reconstruction_plane_based(
            b1, b2, threshold
        )
        self.assertEqual(len(inliers), counts[best])
        R_selected = cv2.Rodrigues(rvec)[0]
        R_best = motions[best][0]
        self.assertTrue(np.allclose(R_selected, R_best, atol=1e-6))
        self.assertTrue(np.allclose(R_selected, R_true, atol=1e-3))


if __name__ == "__main__":
    unittest.main()
