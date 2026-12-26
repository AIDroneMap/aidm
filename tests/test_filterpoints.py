import json
import os
import struct
import tempfile
import unittest
from unittest import mock

from pyproj import CRS

from modules import config
from modules import gsd
from modules import location
from modules import point_cloud
from modules import types
from stages.odm_filterpoints import ODMFilterPoints


class _FakeReconstruction:
    def __init__(self, georeferenced=True, offset=(500000.0, 5000000.0), srs="+proj=utm +zone=32 +datum=WGS84 +units=m +no_defs"):
        self._georeferenced = georeferenced
        self._offset = offset
        self.georef = types.ODM_GeoRef(CRS.from_proj4(srs), *offset) if georeferenced else None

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


def _write_dense_ply(path, points):
    """Write points the way the dense step does, in binary and with normals"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(b"ply\nformat binary_little_endian 1.0\nelement vertex %d\n" % len(points))
        for name in ("float32 x", "float32 y", "float32 z", "uint8 red", "uint8 green", "uint8 blue",
                     "float32 nx", "float32 ny", "float32 nz", "uint8 views"):
            f.write(b"property %s\n" % name.encode())
        f.write(b"end_header\n")
        for i, (x, y, z) in enumerate(points):
            f.write(struct.pack("<3f3B3fB", x, y, z, i % 256, 20, 30, 0.0, 0.6, 0.8, 3))


def _read(path):
    with open(path, 'rb') as f:
        return f.read()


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


class TestAutomaticBoundary(unittest.TestCase):
    def test_boundary_without_a_new_point_cloud(self):
        """A start from odm_georeferencing finds the point cloud, and needs the boundary"""
        self.addCleanup(setattr, config, "args", config.args)
        with tempfile.TemporaryDirectory() as tmp:
            project = os.path.join(tmp, "project")
            os.makedirs(project)
            args = config.config(["--project-path", tmp, "--auto-boundary", "--auto-boundary-distance", "10",
                                  "--rerun-from", "odm_georeferencing", "project"])
            args.project_path = project
            outputs = {"tree": types.ODM_Tree(project), "reconstruction": _FakeReconstruction()}
            _write_reconstruction(outputs["tree"].opensfm_reconstruction, [(0, 0, 50), (50, 0, 50), (0, 50, 50)], [])
            _write_ply(outputs["tree"].filtered_point_cloud, [(0, 0, 0)])
            with mock.patch.object(point_cloud, "filter") as run_filter:
                ODMFilterPoints("odm_filterpoints", args).process(args, outputs)
            run_filter.assert_not_called()
            eastings = [p[0] for p in outputs["boundary"]]
            self.assertAlmostEqual(min(eastings), 499990, delta=0.1)
            self.assertAlmostEqual(max(eastings), 500060, delta=0.1)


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
        write_cloud=_write_ply,
        **reconstruction_args,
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
        write_cloud(input_ply, cloud_points)

        outputs = {
            'tree': tree,
            'reconstruction': _FakeReconstruction(georeferenced=georeferenced, **reconstruction_args),
        }
        if initial_boundary is not None:
            outputs['boundary'] = initial_boundary

        infos = []
        with mock.patch('stages.odm_filterpoints.log.INFO', side_effect=infos.append):
            ODMFilterPoints('odm_filterpoints', args).process(args, outputs)

        extent = point_cloud.get_extent(tree.filtered_point_cloud)
        return extent, outputs, infos

    def _limit_logs(self, infos):
        return [m for m in infos if 'Leaving out points more than' in m]

    def test_drops_far_outlier_cluster_and_logs_limit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
            )

        self.assertLess(extent['maxx'], 100.0)
        self.assertGreaterEqual(extent['maxx'], 40.0)
        self.assertNotIn('boundary', outputs)
        limit_logs = self._limit_logs(infos)
        self.assertEqual(len(limit_logs), 1)
        self.assertIn('500 m', limit_logs[0])
        self.assertIn('--boundary', limit_logs[0])

    def test_diagonal_outlier_cluster_is_dropped(self):
        # Flight height 50 m -> limit 500 m. Near (450, 450) is ~566 m from (50, 50).
        diagonal_cluster = _grid_points(450, 450, 6, 5, 0.5, z=0.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + diagonal_cluster,
            )

        self.assertLess(extent['maxx'], 100.0)
        self.assertLess(extent['maxy'], 100.0)
        self.assertNotIn('boundary', outputs)
        limit_logs = self._limit_logs(infos)
        self.assertEqual(len(limit_logs), 1)
        self.assertIn('500 m', limit_logs[0])
        self.assertIn('--boundary', limit_logs[0])

    def test_clean_cloud_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(tmpdir, self.survey_points)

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
        limit_logs = self._limit_logs(infos)
        self.assertEqual(len(limit_logs), 1)
        self.assertIn('500 m', limit_logs[0])
        self.assertIn('--boundary', limit_logs[0])

    def test_user_boundary_takes_precedence(self):
        user_boundary = [
            (500000.0 - 100.0, 5000000.0 - 100.0),
            (500000.0 + 3500.0, 5000000.0 - 100.0),
            (500000.0 + 3500.0, 5000000.0 + 200.0),
            (500000.0 - 100.0, 5000000.0 + 200.0),
            (500000.0 - 100.0, 5000000.0 - 100.0),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                initial_boundary=user_boundary,
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertEqual(outputs['boundary'], user_boundary)
        self.assertEqual(self._limit_logs(infos), [])

    def test_auto_boundary_takes_precedence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                extra_args=['--auto-boundary', '--auto-boundary-distance', '3500'],
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertIn('boundary', outputs)
        self.assertEqual(self._limit_logs(infos), [])

    def test_non_georeferenced_keeps_far_points(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                georeferenced=False,
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertNotIn('boundary', outputs)
        self.assertEqual(self._limit_logs(infos), [])

    def test_fewer_than_three_shots_keeps_far_points(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                shot_positions=[(0, 0, 50), (50, 0, 50)],
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertNotIn('boundary', outputs)
        self.assertEqual(self._limit_logs(infos), [])

    def test_unknown_flight_height_keeps_far_points(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                recon_points=[(0, 0, 0), (10, 0, 0)],
            )

        self.assertGreater(extent['maxx'], 3000.0)
        self.assertNotIn('boundary', outputs)
        self.assertEqual(self._limit_logs(infos), [])

    def test_fast_orthophoto_drops_far_outlier_cluster(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + self.far_cluster,
                extra_args=['--fast-orthophoto'],
            )

        self.assertLess(extent['maxx'], 100.0)
        self.assertNotIn('boundary', outputs)
        self.assertEqual(len(self._limit_logs(infos)), 1)

    def test_minimum_limit_200m(self):
        # Flight height 10 m -> 10 * 10 = 100 m, clamped up to 200 m.
        shots = [(0, 0, 10), (50, 0, 10), (50, 50, 10), (0, 50, 10)]
        inside_cluster = _grid_points(200, 20, 6, 5, 0.5, z=0.0)   # 150 m from hull
        outside_cluster = _grid_points(350, 20, 6, 5, 0.5, z=0.0)  # 300 m from hull
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + inside_cluster + outside_cluster,
                shot_positions=shots,
            )

        self.assertGreater(extent['maxx'], 199.0)
        self.assertLess(extent['maxx'], 250.0)
        self.assertNotIn('boundary', outputs)
        limit_logs = self._limit_logs(infos)
        self.assertEqual(len(limit_logs), 1)
        self.assertIn('200 m', limit_logs[0])

    def test_height_scaling_limit(self):
        # Flight height 50 m -> 10 * 50 = 500 m.
        inside_cluster = _grid_points(450, 20, 6, 5, 0.5, z=0.0)   # 400 m from hull
        outside_cluster = _grid_points(650, 20, 6, 5, 0.5, z=0.0)  # 600 m from hull
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, outputs, infos = self._run_stage(
                tmpdir,
                self.survey_points + inside_cluster + outside_cluster,
            )

        self.assertGreater(extent['maxx'], 449.0)
        self.assertLess(extent['maxx'], 550.0)
        self.assertNotIn('boundary', outputs)
        limit_logs = self._limit_logs(infos)
        self.assertEqual(len(limit_logs), 1)
        self.assertIn('500 m', limit_logs[0])

    # Height limit. The survey has its ground at 0 and a flight height of 50 m,
    # so the limit lies at -20 m. The deep group stands beside the field, inside
    # the horizontal limit, and has more points than the field.

    def _deep_group(self, z):
        return _grid_points(200, 20, 20, 10, 0.5, z=z)

    def _height_logs(self, infos):
        return [m for m in infos if m.startswith('Height limit:')]

    def _filter_without_height_limit(self, tmpdir, name, points, write_cloud=_write_ply):
        source, target, stats = [os.path.join(tmpdir, name + e) for e in ('_in.ply', '.ply', '.json')]
        write_cloud(source, points)
        point_cloud.filter(source, target, stats)
        return _read(target), _read(stats)

    def test_deep_group_is_left_out(self):
        for write_cloud, options in ((_write_ply, []), (_write_dense_ply, []), (_write_ply, ['--fast-orthophoto'])):
            with self.subTest(write_cloud=write_cloud.__name__, options=options), \
                    tempfile.TemporaryDirectory() as tmpdir:
                # The group comes last, so the other points stay the first ones
                extent, _, infos = self._run_stage(tmpdir, self.survey_points + self._deep_group(-60.0),
                                                   extra_args=options, write_cloud=write_cloud)
                tree = types.ODM_Tree(tmpdir)
                uncut, uncut_stats = self._filter_without_height_limit(
                    tmpdir, 'uncut', self.survey_points + self._deep_group(-60.0), write_cloud)
                _, survey_stats = self._filter_without_height_limit(tmpdir, 'survey', self.survey_points, write_cloud)
                cut = _read(tree.filtered_point_cloud)
                spacing = json.loads(_read(tree.filtered_point_cloud_stats))["spacing"]

                self.assertEqual(extent['minz'], 0.0)
                self.assertEqual(extent['maxx'], 45.0)
                self.assertIn(b"element vertex 300\n", uncut)
                self.assertEqual(cut, uncut.replace(b"element vertex 300\n", b"element vertex 100\n")[:len(cut)])
                self.assertEqual(point_cloud.ply_info(tree.filtered_point_cloud)['vertex_count'], 100)
                self.assertNotEqual(json.loads(uncut_stats)["spacing"], spacing)
                self.assertEqual(json.loads(survey_stats)["spacing"], spacing)
                logs = self._height_logs(infos)
                self.assertEqual(len(logs), 1)
                self.assertIn('200 of 300 points', logs[0])
                self.assertIn('below -20.0 m', logs[0])

    def test_cloud_above_height_limit_is_unchanged(self):
        points = self.survey_points + self._deep_group(-19.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            _, _, infos = self._run_stage(tmpdir, points, write_cloud=_write_dense_ply)
            tree = types.ODM_Tree(tmpdir)
            expected = self._filter_without_height_limit(tmpdir, 'expected', points, _write_dense_ply)
            self.assertEqual((_read(tree.filtered_point_cloud), _read(tree.filtered_point_cloud_stats)), expected)
        self.assertIn('0 of 300 points', self._height_logs(infos)[0])

    def test_no_height_limit_without_flight_height(self):
        for case in ({"recon_points": [(0, 0, 0), (10, 0, 0)]}, {"gps_accuracy": None}, {"georeferenced": False}):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                extent, _, infos = self._run_stage(tmpdir, self.survey_points + self._deep_group(-60.0), **case)
                self.assertEqual(extent['minz'], -60.0)
                self.assertEqual(self._height_logs(infos), [])

    def test_unit_of_the_coordinate_system(self):
        shifted = "+proj=tmerc +lat_0=0 +lon_0=9 +k=0.9996 +x_0=1500000 +ellps=intl +no_defs "
        cases = [
            ("WGS84 UTM 32N", True),
            (shifted + "+units=m +towgs84=-104.1,-49.1,-9.9,0.971,-2.917,0.714,-11.68", True),
            (shifted + "+units=m +nadgrids=@null", True),
            (shifted + "+units=us-ft +towgs84=1,2,3", False),
            ("+proj=utm +zone=32 +datum=WGS84 +units=m +vunits=us-ft +no_defs", False),
            ("EPSG:7405", True),   # compound, all in meters
            ("EPSG:2229", False),  # feet
            ("EPSG:4326", False),  # geographic
            ("EPSG:4979", False),  # geographic, with heights in meters
            ("EPSG:4978", False),  # geocentric
        ]
        for header, expected in cases:
            with self.subTest(header=header):
                self.assertIs(types.ODM_GeoRef(location.parse_srs_header(header), 0, 0).is_in_meters(), expected)
        without_axes = mock.Mock(is_projected=True, axis_info=[])
        self.assertIs(types.ODM_GeoRef(without_axes, 0, 0).is_in_meters(), False)

    def test_control_points_in_feet_make_a_job_in_meters(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            gcp, coords, utm, geo = [os.path.join(tmpdir, n) for n in ("gcp.txt", "coords.txt", "utm.txt", "geo.txt")]
            with open(gcp, "w") as f:
                f.write("EPSG:2229\n6480000 1840000 300 10 10 a.jpg\n")
            reconstruction = types.ODM_Reconstruction([mock.Mock(filename="a.jpg", band_name="RGB")])
            georef = reconstruction.georeference_with_gcp(gcp, coords, utm, geo)
        self.assertTrue(georef.is_in_meters())

    def test_failing_height_limit_does_not_stop_the_job(self):
        points = self.survey_points + self._deep_group(-60.0)
        broken = {
            "limit": (gsd, 'opensfm_reconstruction_height_percentile', {"side_effect": ValueError("no")}),
            "limit is not a number": (gsd, 'opensfm_reconstruction_height_percentile', {"return_value": float("nan")}),
            "spacing": (point_cloud, 'estimate_spacing', {"side_effect": OSError("disk full")}),
        }
        for name, (module, function, behavior) in broken.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmpdir, \
                    mock.patch.object(module, function, **behavior):
                self._run_stage(tmpdir, points, write_cloud=_write_dense_ply)
                tree = types.ODM_Tree(tmpdir)
                expected = self._filter_without_height_limit(tmpdir, 'expected', points, _write_dense_ply)
                self.assertEqual((_read(tree.filtered_point_cloud), _read(tree.filtered_point_cloud_stats)), expected)
                self.assertEqual(sorted(os.listdir(tree.odm_filterpoints)),
                                 ["point_cloud.ply", "point_cloud_stats.json"])

    def test_failing_flight_height_with_a_boundary_does_not_stop_the_job(self):
        boundary = [(500000.0 + x, 5000000.0 + y) for x, y in
                    ((-100, -100), (1000, -100), (1000, 1000), (-100, 1000), (-100, -100))]
        with tempfile.TemporaryDirectory() as tmpdir, \
                mock.patch.object(gsd, 'opensfm_reconstruction_flight_height', side_effect=ValueError("no")):
            extent, _, _ = self._run_stage(tmpdir, self.survey_points + self._deep_group(-60.0),
                                           initial_boundary=boundary)
        self.assertEqual(extent['minz'], -60.0)

    def test_height_limit_that_leaves_hardly_a_point_is_not_used(self):
        # Without the statistical filter, so that the points above the limit stay
        for above in (0, 1, 2, 3):
            with self.subTest(above=above), tempfile.TemporaryDirectory() as tmpdir:
                self._run_stage(tmpdir, self.survey_points[:above] + self._deep_group(-60.0),
                                extra_args=['--pc-filter', '0'])
                tree = types.ODM_Tree(tmpdir)
                self.assertEqual(point_cloud.ply_info(tree.filtered_point_cloud)['vertex_count'],
                                 3 if above == 3 else 200 + above)
                self.assertTrue(0 < json.loads(_read(tree.filtered_point_cloud_stats))["spacing"] < 100)

    def test_no_height_limit_in_feet(self):
        srs = "+proj=lcc +lat_0=33.5 +lon_0=-118 +lat_1=35.47 +lat_2=34.03 +datum=NAD83 +units=us-ft +no_defs"
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, _, infos = self._run_stage(tmpdir, self.survey_points + self._deep_group(-60.0), srs=srs)
        self.assertEqual(extent['minz'], -60.0)
        self.assertEqual(self._height_logs(infos), [])
        self.assertEqual(len(self._limit_logs(infos)), 1)

    def test_height_limit_follows_flight_height(self):
        # Flight height 200 m -> margin 0.25 * 200 = 50 m
        shots = [(x, y, 200) for x, y, _ in self.survey_shots]
        for z, lowest in ((-49.0, -49.0), (-51.0, 0.0)):
            with self.subTest(z=z), tempfile.TemporaryDirectory() as tmpdir:
                extent, _, _ = self._run_stage(tmpdir, self.survey_points + self._deep_group(z), shot_positions=shots)
                self.assertEqual(extent['minz'], lowest)

    def test_stray_sparse_points_do_not_move_height_limit(self):
        sparse = _grid_points(0, 0, 20, 20, 2.5) + [(20, 20, -500.0), (30, 30, -700.0)]
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, _, _ = self._run_stage(tmpdir, self.survey_points + self._deep_group(-60.0), recon_points=sparse)
        self.assertEqual(extent['minz'], 0.0)

    def test_height_limit_with_boundary(self):
        boundary = [(500000.0 + x, 5000000.0 + y) for x, y in
                    ((-100, -100), (1000, -100), (1000, 1000), (-100, 1000), (-100, -100))]
        with tempfile.TemporaryDirectory() as tmpdir:
            extent, _, _ = self._run_stage(tmpdir, self.survey_points + self._deep_group(-60.0),
                                           initial_boundary=boundary)
        self.assertEqual(extent['minz'], 0.0)

    def test_height_limit_reads_cloud_in_blocks(self):
        results = []
        for block_size in (7, 1000):
            with tempfile.TemporaryDirectory() as tmpdir, \
                    mock.patch.object(point_cloud, 'PLY_BLOCK_SIZE', block_size):
                self._run_stage(tmpdir, self._deep_group(-60.0) + self.survey_points, write_cloud=_write_dense_ply)
                tree = types.ODM_Tree(tmpdir)
                results.append((_read(tree.filtered_point_cloud), _read(tree.filtered_point_cloud_stats)))
        self.assertEqual(results[0], results[1])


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
