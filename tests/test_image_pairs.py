"""
Which photos the engine pairs for the feature matching. The photos carry the
metadata of flights made by calculation, the engine writes the OpenSfM project,
and the pair selection of the installed OpenSfM reads it.
"""
import contextlib
import io
import json
import math
import os
import tempfile
import unittest
from unittest import mock

import numpy as np
import yaml

from modules import config, location, types
from modules.gcp import GCPFile
from modules.osfm import OSFMContext
from opensfm.dataset import DataSet
from opensfm.pairs_selection import match_candidates_from_metadata
from stages.dataset import ODMLoadDatasetStage
from stages.run_opensfm import ODMOpenSfMStage
from stages.splitmerge import ODMSplitStage
from test_xmp import build_xmp_packet, load_photo, make_exif

LATITUDE, LONGITUDE, GROUND = 45.0, 9.0, 100.0
METRES_PER_DEGREE = 111320.0
GIMBAL_TAGS = ('drone-dji:GimbalYawDegree', 'drone-dji:GimbalPitchDegree', 'drone-dji:GimbalRollDegree')


def grid(lines=6, photos=10, step=12.0, gap=24.0):
    """Place (line, number along the line) and east, north, flight yaw of a survey flown back and forth."""
    flight = []
    for line in range(lines):
        for i in range(photos):
            along = i if line % 2 == 0 else photos - 1 - i
            flight.append(((line, along), line * gap, along * step, 0.0 if line % 2 == 0 else 180.0))
    return flight


class StopHere(Exception):
    """Raised in place of the first OpenSfM command."""


class ImagePairsTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = os.path.join(tmp.name, 'project')
        self.images = os.path.join(self.project, 'images')
        os.makedirs(self.images)

    def photo(self, number, east=0.0, north=0.0, height=60.0, flight_yaw=0.0, gimbal=None, position=True):
        tags = {'drone-dji:FlightYawDegree': flight_yaw}
        if position:
            tags.update({
                'drone-dji:Latitude': LATITUDE + north / METRES_PER_DEGREE,
                'drone-dji:Longitude': LONGITUDE + east / (METRES_PER_DEGREE * math.cos(math.radians(LATITUDE))),
                'drone-dji:AbsoluteAltitude': GROUND + height,
                'drone-dji:RelativeAltitude': height,
            })
        if gimbal is not None:
            tags.update(zip(GIMBAL_TAGS, gimbal))
        return load_photo(self.images, '%04d.jpg' % number, build_xmp_packet((tags, {})), make_exif('DJI', 'Example'))

    def reconstruction(self, photos):
        reconstruction = types.ODM_Reconstruction(photos)
        reconstruction.georef = types.ODM_GeoRef(location.parse_srs_header('WGS84 UTM 32N'), 500000.0, 4982950.0)
        reconstruction.gcp = GCPFile(None)
        return reconstruction

    def args(self, *options):
        args = config.config(['--project-path', os.path.dirname(self.project), *options, 'project'])
        args.project_path = self.project
        return args

    def pairs(self, photos, *options):
        """The pairs that OpenSfM chooses from the project that the engine writes, as numbers of photos."""
        args = self.args(*options)
        octx = OSFMContext(os.path.join(self.project, 'opensfm'))
        octx.setup(args, self.images, photos, self.reconstruction(photos), rerun=True)
        octx.photos_to_metadata(photos, args.rolling_shutter, args.rolling_shutter_readout, args.gps_accuracy)
        with open(octx.get_config_file_path()) as f:
            self.settings = yaml.safe_load(f)

        data = DataSet(octx.opensfm_project_path)
        images = data.images()
        np.random.seed(0)  # OpenSfM shakes the points to find more pairs
        pairs, _ = match_candidates_from_metadata(images, images, {i: data.load_exif(i) for i in images}, data, {})
        return {tuple(sorted(int(name[:4]) for name in pair)) for pair in pairs}


class TestImagePairs(ImagePairsTestCase):
    def survey(self, gimbal, **kwargs):
        return [self.photo(n, east, north, flight_yaw=yaw, gimbal=gimbal, **kwargs)
                for n, (_, east, north, yaw) in enumerate(grid())]

    def orbit(self, count=40, radius=40.0, height=30.0):
        """An orbit that aims at the ground in its centre, with the position error of a drone."""
        errors = np.random.default_rng(0).normal(0, 0.5, (count, 2))
        photos = []
        for n in range(count):
            angle = 2 * math.pi * n / count
            photos.append(self.photo(
                n, radius * math.sin(angle) + errors[n][0], radius * math.cos(angle) + errors[n][1], height,
                gimbal=((math.degrees(angle) + 360) % 360 - 180, -math.degrees(math.atan2(height, radius)), 0.0)))
        return photos

    def test_drone_without_gimbal_angles_gets_the_pairs_of_its_positions(self):
        zeros = self.pairs(self.survey(('+0.00', '+0.00', '+0.00')))
        self.assertEqual(zeros, self.pairs(self.survey(None)))

        number = {place: n for n, (place, _, _, _) in enumerate(grid())}
        beside = {tuple(sorted((n, number[(line + a, along + b)])))
                  for (line, along), n in number.items() for a, b in ((0, 1), (1, 0)) if (line + a, along + b) in number}
        self.assertEqual(beside - zeros, set())

    def test_orbit_around_a_point_on_the_ground_holds_together(self):
        photos = self.orbit()
        pairs = self.pairs(photos)
        self.assertEqual({(n, n + 1) for n in range(len(photos) - 1)} - pairs, set())

    def test_photos_without_positions_are_paired_with_all_others(self):
        # As a job that takes its position from a ground control point file
        photos = [self.photo(n, position=False) for n in range(12)]
        self.assertEqual(len(self.pairs(photos)), 12 * 11 // 2)

        photos = [self.photo(n, east, north, position=n != 7) for n, (_, east, north, _) in enumerate(grid(4, 4))]
        self.assertEqual(sum(7 in pair for pair in self.pairs(photos)), len(photos) - 1)

    def test_options_for_the_pairs_keep_their_meaning(self):
        photos = self.survey(None)
        self.pairs(photos)
        self.assertEqual(self.settings['matching_order_neighbors'], 6)

        self.pairs(photos, '--matcher-neighbors', '8')
        self.assertEqual((self.settings['matching_gps_neighbors'], self.settings['matching_graph_rounds']), (8, 0))
        self.assertNotIn('matching_order_neighbors', self.settings)

        self.pairs(photos[:3])
        self.assertNotIn('matching_order_neighbors', self.settings)

        # --matcher-order counts only for a job that is not georeferenced
        self.pairs(photos, '--matcher-order', '2')
        self.assertEqual(self.settings['matching_order_neighbors'], 6)
        with mock.patch.object(types.ODM_Reconstruction, 'is_georeferenced', return_value=False):
            self.pairs(photos, '--matcher-order', '2')
        self.assertEqual(self.settings['matching_order_neighbors'], 2)


class TestAnglesForTheReconstruction(ImagePairsTestCase):
    def run_until_first_command(self, stage_class, name, photos, *options):
        """Run a stage up to its first OpenSfM command and return the photos that got angles."""
        args = self.args(*options)
        outputs = {'tree': types.ODM_Tree(self.project), 'reconstruction': self.reconstruction(photos)}
        with mock.patch.object(OSFMContext, 'run', side_effect=StopHere), self.assertRaises(StopHere):
            stage_class(name, args).process(args, outputs)

        def has_angles(photo):
            with open(os.path.join(self.project, 'opensfm', 'exif', photo.filename + '.exif')) as f:
                return 'opk' in json.load(f)
        return [has_angles(p) for p in photos]

    def test_triangulation_gets_the_angles_near_the_horizon_too(self):
        stages = ((ODMOpenSfMStage, 'opensfm', ()), (ODMSplitStage, 'split', ('--split', '2')))
        for stage_class, name, options in stages:
            for algorithm, expected in (('incremental', [True, True, False, False]), ('triangulation', [True] * 4)):
                with self.subTest(stage=name, algorithm=algorithm):
                    photos = [self.photo(n, east=10.0 * n, gimbal=(90, pitch, 0))
                              for n, pitch in enumerate((-90, -45, 0, 10))]
                    self.assertEqual(self.run_until_first_command(
                        stage_class, name, photos, '--rerun-all', '--sfm-algorithm', algorithm, *options), expected)

    def test_triangulation_is_refused_when_the_drone_does_not_know_its_angles(self):
        self.photo(0, gimbal=(90, -90, 0))
        self.photo(1, east=10.0, gimbal=('+0.00', '+0.00', '+0.00'))
        args = self.args('--sfm-algorithm', 'triangulation')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            ODMLoadDatasetStage('dataset', args).process(args, {})
        self.assertEqual(args.sfm_algorithm, 'incremental')
        self.assertIn('No omega/phi/kappa angles found in input photos (0001.jpg)', output.getvalue())


if __name__ == '__main__':
    unittest.main()
