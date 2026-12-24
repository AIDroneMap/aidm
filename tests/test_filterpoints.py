import errno
import json
import os
import tempfile
import unittest
from unittest import mock

from modules import config
from modules import gsd
from modules import point_cloud
from modules import types
from stages.odm_filterpoints import ODMFilterPoints


class _FakeReconstruction:
    def __init__(self, georeferenced=True, offset=(500000.0, 5000000.0)):
        self._georeferenced = georeferenced
        self._offset = offset

    def is_georeferenced(self):
        return self._georeferenced

    def get_proj_offset(self):
        return self._offset if self._georeferenced else (None, None)


def _grid_points(x0, y0, count_x, count_y, step, z=0.0):
    return [
        (x0 + i * step, y0 + j * step, z)
        for i in range(count_x)
        for j in range(count_y)
    ]


def _write_ply(path, points):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write("ply\n")
        f.write("format ascii 1.0\n")
        f.write("element vertex %d\n" % len(points))
        f.write("property float x\n")
        f.write("property float y\n")
        f.write("property float z\n")
        f.write("property uchar red\n")
        f.write("property uchar green\n")
        f.write("property uchar blue\n")
        f.write("property uchar views\n")
        f.write("end_header\n")
        for x, y, z in points:
            f.write("%.3f %.3f %.3f 128 128 128 3\n" % (x, y, z))


def _write_reconstruction(path, shot_positions, points, gps_accuracy=1.0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    shots = {}
    for idx, (x, y, z) in enumerate(shot_positions):
        shot = {
            "rotation": [0.0, 0.0, 0.0],
            "translation": [-float(x), -float(y), -float(z)],
            "camera": "cam1",
        }
        if gps_accuracy is not None:
            shot["gps_accuracy"] = [gps_accuracy, gps_accuracy, gps_accuracy]
        shots["img_%02d.jpg" % idx] = shot

    recon = [{
        "cameras": {
            "cam1": {
                "projection_type": "perspective",
                "width": 4000,
                "height": 3000,
                "focal": 0.8,
            }
        },
        "shots": shots,
        "points": {
            str(idx): {"coordinates": [float(x), float(y), float(z)]}
            for idx, (x, y, z) in enumerate(points)
        },
    }]
    with open(path, 'w') as f:
        json.dump(recon, f)


class TestFilterPointsOutlierLimit(unittest.TestCase):
    def setUp(self):
        self._saved_args = config.args
        self.survey_shots = [(0, 0, 50), (50, 0, 50), (50, 50, 50), (0, 50, 50)]
        self.survey_points = _grid_points(0, 0, 10, 10, 5.0, z=0.0)
        # Tightly grouped cluster reaching 3000 m beyond the camera hull so SOR keeps it.
        self.far_cluster = _grid_points(3047.5, 20, 6, 5, 0.5, z=0.0)

    def tearDown(self):
        config.args = self._saved_args

    def _run_stage(
        self,
        tmpdir,
        cloud_points,
        shot_positions=None,
        recon_points=None,
        georeferenced=True,
        extra_args=None,
        initial_boundary=None,
        gps_accuracy=1.0,
    ):
        tree = types.ODM_Tree(tmpdir)
        argv = ['--project-path', tmpdir] + (extra_args or [])
        args = config.config(argv)

        if shot_positions is None:
            shot_positions = self.survey_shots
        if recon_points is None:
            recon_points = self.survey_points

        _write_reconstruction(
            tree.opensfm_reconstruction,
            shot_positions,
            recon_points,
            gps_accuracy=gps_accuracy,
        )

        input_ply = os.path.join(tree.opensfm, 'reconstruction.ply') if args.fast_orthophoto else tree.openmvs_model
        _write_ply(input_ply, cloud_points)

        outputs = {
            'tree': tree,
            'reconstruction': _FakeReconstruction(georeferenced=georeferenced),
        }
        if initial_boundary is not None:
            outputs['boundary'] = initial_boundary

        warnings = []
        with mock.patch('stages.odm_filterpoints.log.WARNING', side_effect=warnings.append):
            ODMFilterPoints('odm_filterpoints', args).process(args, outputs)

        extent = point_cloud.get_extent(tree.filtered_point_cloud)
        return extent, outputs, warnings

    def test_drops_far_outlier_cluster_and_warns(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
            )

        self.assertLess(extent['maxx'], 100.0)
        self.assertGreaterEqual(extent['maxx'], 40.0)
        self.assertNotIn('boundary', outputs)

        outlier_warnings = [w for w in warnings if 'Dropped points more than' in w]
        self.assertEqual(len(outlier_warnings), 1)
        self.assertIn('3000', outlier_warnings[0])
        self.assertIn('--boundary', outlier_warnings[0])
        self.assertIn('now ', outlier_warnings[0])

    def test_clean_cloud_passes_no_boundary_and_does_not_warn(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(point_cloud, 'filter', wraps=point_cloud.filter) as filter_mock:
                extent, outputs, warnings = self._run_stage(tmpdir, self.survey_points)

            tree = types.ODM_Tree(tmpdir)
            args = config.config(['--project-path', tmpdir])
            ref_ply = os.path.join(tmpdir, 'ref_point_cloud.ply')
            ref_stats = os.path.join(tmpdir, 'ref_point_cloud_stats.json')
            point_cloud.filter(
                tree.openmvs_model,
                ref_ply,
                ref_stats,
                standard_deviation=args.pc_filter,
                sample_radius=args.pc_sample,
                boundary=None,
                max_concurrency=args.max_concurrency,
            )

            with open(tree.filtered_point_cloud, 'rb') as actual, open(ref_ply, 'rb') as expected:
                self.assertEqual(actual.read(), expected.read())
            with open(tree.filtered_point_cloud_stats, 'rb') as actual, open(ref_stats, 'rb') as expected:
                self.assertEqual(actual.read(), expected.read())

        self.assertAlmostEqual(extent['minx'], 0.0, places=2)
        self.assertAlmostEqual(extent['maxx'], 45.0, places=2)
        self.assertNotIn('boundary', outputs)
        self.assertEqual([w for w in warnings if 'Dropped points more than' in w], [])
        self.assertIsNone(filter_mock.call_args.kwargs['boundary'])

    def test_diagonal_outlier_cluster_inside_envelope_warns_and_drops(self):
        # Flight height 50 m -> limit 500 m. Near (450, 450) is ~566 m from (50, 50)
        # so it lies outside the buffered hull even though x and y stay inside the envelope.
        diagonal_cluster = _grid_points(450, 450, 6, 5, 0.5, z=0.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + diagonal_cluster,
            )

        self.assertLess(extent['maxx'], 100.0)
        self.assertLess(extent['maxy'], 100.0)
        self.assertNotIn('boundary', outputs)

        outlier_warnings = [w for w in warnings if 'Dropped points more than' in w]
        self.assertEqual(len(outlier_warnings), 1)
        self.assertIn('500 m', outlier_warnings[0])
        self.assertIn('569 m', outlier_warnings[0])
        self.assertIn('--boundary', outlier_warnings[0])
        self.assertIn('now ', outlier_warnings[0])

    def test_l_shaped_clean_cloud_passes_no_boundary_and_does_not_warn(self):
        # Both clusters are 400 m from the camera hull (inside the 500 m limit),
        # while the empty bbox corner (452.5, 452.0) is outside the limit polygon.
        east_cluster = _grid_points(450, 20, 6, 5, 0.5, z=0.0)
        north_cluster = _grid_points(20, 450, 6, 5, 0.5, z=0.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(point_cloud, 'filter', wraps=point_cloud.filter) as filter_mock:
                extent, outputs, warnings = self._run_stage(
                    tmpdir,
                    self.survey_points + east_cluster + north_cluster,
                )

        self.assertGreater(extent['maxx'], 449.0)
        self.assertGreater(extent['maxy'], 449.0)
        self.assertNotIn('boundary', outputs)
        self.assertEqual([w for w in warnings if 'Dropped points more than' in w], [])
        self.assertIsNone(filter_mock.call_args.kwargs['boundary'])

    def test_l_shaped_cloud_with_far_cluster_reports_actual_retained_reach(self):
        # Retained east/north clusters reach 402.5 m (rounds to 402 m), not the 569 m bbox corner.
        east_cluster = _grid_points(450, 20, 6, 5, 0.5, z=0.0)
        north_cluster = _grid_points(20, 450, 6, 5, 0.5, z=0.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + east_cluster + north_cluster + self.far_cluster,
            )

        self.assertGreater(extent['maxx'], 449.0)
        self.assertLess(extent['maxx'], 500.0)
        self.assertGreater(extent['maxy'], 449.0)
        self.assertLess(extent['maxy'], 500.0)
        self.assertNotIn('boundary', outputs)
        outlier_warnings = [w for w in warnings if 'Dropped points more than' in w]
        self.assertEqual(len(outlier_warnings), 1)
        self.assertIn('3000 m', outlier_warnings[0])
        self.assertIn('now 402 m', outlier_warnings[0])

    def test_separate_far_clusters_report_actual_original_reach(self):
        # Separate clusters at 3000 m east and 3000 m north must report 3000 m, not the ~4243 m bbox corner.
        far_north_cluster = _grid_points(20, 3047.5, 6, 5, 0.5, z=0.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster + far_north_cluster,
            )

        self.assertLess(extent['maxx'], 100.0)
        self.assertLess(extent['maxy'], 100.0)
        self.assertNotIn('boundary', outputs)
        outlier_warnings = [w for w in warnings if 'Dropped points more than' in w]
        self.assertEqual(len(outlier_warnings), 1)
        self.assertIn('3000 m', outlier_warnings[0])
        self.assertIn('now 0 m', outlier_warnings[0])

    def test_reach_calculation_uses_no_temp_files_across_chunks(self):
        east_cluster = _grid_points(450, 20, 6, 5, 0.5, z=0.0)
        north_cluster = _grid_points(20, 450, 6, 5, 0.5, z=0.0)
        orig_max_dist = point_cloud.max_distance_from_geometry

        def chunked_no_tmp(path, geom, outside_geom=None, chunk_size=16):
            with mock.patch(
                'modules.point_cloud.tempfile.mkstemp',
                side_effect=OSError(errno.ENOSPC, 'No space left on device'),
            ):
                return orig_max_dist(path, geom, outside_geom=outside_geom, chunk_size=16)

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(point_cloud, 'max_distance_from_geometry', side_effect=chunked_no_tmp) as dist_mock:
                extent, outputs, warnings = self._run_stage(
                    tmpdir,
                    self.survey_points + east_cluster + north_cluster + self.far_cluster,
                )

        self.assertEqual(dist_mock.call_count, 2)
        self.assertLess(extent['maxx'], 500.0)
        self.assertNotIn('boundary', outputs)
        outlier_warnings = [w for w in warnings if 'Dropped points more than' in w]
        self.assertEqual(len(outlier_warnings), 1)
        self.assertIn('3000 m', outlier_warnings[0])
        self.assertIn('now 402 m', outlier_warnings[0])

    def test_user_boundary_takes_precedence(self):
        user_boundary = [
            (500000.0 - 100.0, 5000000.0 - 100.0),
            (500000.0 + 3500.0, 5000000.0 - 100.0),
            (500000.0 + 3500.0, 5000000.0 + 200.0),
            (500000.0 - 100.0, 5000000.0 + 200.0),
            (500000.0 - 100.0, 5000000.0 - 100.0),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                initial_boundary=user_boundary,
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertEqual(outputs['boundary'], user_boundary)
        self.assertEqual([w for w in warnings if 'Dropped points more than' in w], [])

    def test_auto_boundary_takes_precedence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                extra_args=['--auto-boundary', '--auto-boundary-distance', '3500'],
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertIn('boundary', outputs)
        self.assertEqual([w for w in warnings if 'Dropped points more than' in w], [])

    def test_non_georeferenced_keeps_far_points(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                georeferenced=False,
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertNotIn('boundary', outputs)
        self.assertEqual([w for w in warnings if 'Dropped points more than' in w], [])

    def test_fewer_than_three_shots_keeps_far_points(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                shot_positions=[(0, 0, 50), (50, 0, 50)],
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertNotIn('boundary', outputs)
        self.assertEqual([w for w in warnings if 'Dropped points more than' in w], [])

    def test_unknown_flight_height_keeps_far_points(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                recon_points=[(0, 0, 0), (10, 0, 0)],
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertNotIn('boundary', outputs)
        self.assertEqual([w for w in warnings if 'Dropped points more than' in w], [])

    def test_fast_orthophoto_drops_far_outlier_cluster(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                extra_args=['--fast-orthophoto'],
            )

        self.assertLess(extent['maxx'], 100.0)
        self.assertNotIn('boundary', outputs)
        self.assertEqual(len([w for w in warnings if 'Dropped points more than' in w]), 1)

    def test_minimum_limit_200m(self):
        # Flight height 10 m -> 10 * 10 = 100 m, clamped up to 200 m.
        shots = [(0, 0, 10), (50, 0, 10), (50, 50, 10), (0, 50, 10)]
        inside_cluster = _grid_points(200, 20, 6, 5, 0.5, z=0.0)   # 150 m from hull
        outside_cluster = _grid_points(350, 20, 6, 5, 0.5, z=0.0)  # 300 m from hull
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + inside_cluster + outside_cluster,
                shot_positions=shots,
            )

        self.assertGreater(extent['maxx'], 199.0)
        self.assertLess(extent['maxx'], 250.0)
        self.assertNotIn('boundary', outputs)
        outlier_warnings = [w for w in warnings if 'Dropped points more than' in w]
        self.assertEqual(len(outlier_warnings), 1)
        self.assertIn('200 m', outlier_warnings[0])

    def test_height_scaling_limit(self):
        # Flight height 50 m -> 10 * 50 = 500 m.
        inside_cluster = _grid_points(450, 20, 6, 5, 0.5, z=0.0)   # 400 m from hull
        outside_cluster = _grid_points(650, 20, 6, 5, 0.5, z=0.0)  # 600 m from hull
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, warnings = self._run_stage(
                tmpdir,
                self.survey_points + inside_cluster + outside_cluster,
            )

        self.assertGreater(extent['maxx'], 449.0)
        self.assertLess(extent['maxx'], 550.0)
        self.assertNotIn('boundary', outputs)
        outlier_warnings = [w for w in warnings if 'Dropped points more than' in w]
        self.assertEqual(len(outlier_warnings), 1)
        self.assertIn('500 m', outlier_warnings[0])


class TestFlightHeight(unittest.TestCase):
    def test_flight_height_cases(self):
        shots = [(0, 0, 60), (50, 0, 60), (50, 50, 60), (0, 50, 60)]
        ground = [(0, 0, 10), (50, 0, 10), (50, 50, 10), (0, 50, 10)]

        with tempfile.TemporaryDirectory() as tmpdir:
            recon_path = os.path.join(tmpdir, 'reconstruction.json')

            _write_reconstruction(recon_path, shots, ground)
            self.assertAlmostEqual(gsd.opensfm_reconstruction_flight_height(recon_path), 50.0)

            _write_reconstruction(recon_path, shots, ground[:2])
            self.assertIsNone(gsd.opensfm_reconstruction_flight_height(recon_path))

            _write_reconstruction(recon_path, shots, ground, gps_accuracy=None)
            self.assertIsNone(gsd.opensfm_reconstruction_flight_height(recon_path))

            flat_ground = [(x, y, 60) for x, y, _ in ground]
            _write_reconstruction(recon_path, shots, flat_ground)
            self.assertIsNone(gsd.opensfm_reconstruction_flight_height(recon_path))

            flipped_ground = [(x, y, 110) for x, y, _ in ground]
            _write_reconstruction(recon_path, shots, flipped_ground)
            with mock.patch.object(gsd.log, 'WARNING'):
                self.assertAlmostEqual(gsd.opensfm_reconstruction_flight_height(recon_path), 50.0)


if __name__ == '__main__':
    unittest.main()
