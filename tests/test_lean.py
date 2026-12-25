"""
The warning for heights that tilt the model. The surveys are made up: the
model of each is the true survey, fitted to the positions of its photos in
space, as OpenSfM fits it.
"""
import contextlib
import io
import os
import re
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np
from opensfm import pygeometry, pymap, transformations, types
from opensfm.dataset import DataSet
from pyproj import CRS

from modules import config, lean
from modules import types as engine_types
from modules.gcp import GCPFile
from modules.osfm import OSFMContext
from stages.run_opensfm import ODMOpenSfMStage

WARNING = re.compile(r"cameras of the model lean about (\d+) degrees.*heights are probably wrong.*geo\.txt")

LINES, PHOTOS_PER_LINE = 6, 14
PHOTOS = LINES * PHOTOS_PER_LINE
CLIMB = np.linspace(0, 100, PHOTOS)
GPS_NOISE = np.array([1, 1, 2])


def turn(degrees, axis):
    """Rotation around an axis of the map"""
    return transformations.rotation_matrix(np.radians(degrees), axis)[:3, :3]


def lines(width=100, length=150):
    """A flight in lines back and forth at one height, in the order of the photos"""
    positions = []
    for i, x in enumerate(np.linspace(0, width, LINES)):
        y = np.linspace(0, length, PHOTOS_PER_LINE)
        positions += [(x, v, 0) for v in (y if i % 2 == 0 else y[::-1])]
    return np.array(positions)


def angles(omega, phi):
    return {"omega": omega, "phi": phi, "kappa": 0.0}


def job(positions, tilt=np.eye(3), wrong_heights=0, gps_noise=GPS_NOISE, height=True, opk=None):
    """
    :param positions true positions of the cameras
    :param tilt turns all cameras, or each one. They look straight down give or take 4 degrees
    :param wrong_heights metres that the heights in the photos are too high
    :return the reconstruction and the photos of the job
    """
    random = np.random.default_rng(1)
    measured = positions + gps_noise * random.normal(size=positions.shape)
    measured[:, 2] += 200 + wrong_heights
    if not height:
        measured[:, 2] = 0
    fit = transformations.superimposition_matrix(positions.T, measured.T, scale=True)
    rotation = fit[:3, :3] / np.cbrt(np.linalg.det(fit[:3, :3]))

    reconstruction = types.Reconstruction()
    camera = pygeometry.Camera.create_perspective(0.8, 0, 0)
    camera.id = "camera"
    reconstruction.add_camera(camera)
    photos = []
    for i, (position, tilt) in enumerate(zip(positions, np.broadcast_to(tilt, (len(positions), 3, 3)))):
        wobble = turn(random.normal(0, 4), [1, 0, 0]) @ turn(random.normal(0, 4), [0, 1, 0])
        pose = pygeometry.Pose()
        pose.set_rotation_matrix(np.diag([1, -1, -1]) @ (rotation @ tilt @ wobble).T)
        pose.set_origin(fit[:3, :3] @ position + fit[:3, 3])
        shot = reconstruction.create_shot("%03d.jpg" % i, "camera", pose)
        metadata = pymap.ShotMeasurements()
        metadata.gps_position.value = measured[i]
        shot.metadata = metadata
        photos.append(SimpleNamespace(filename=shot.id, band_name="RGB", band_index=0,
                                      has_opk=lambda: opk is not None, **(opk or angles(0, 0))))
    return reconstruction, photos


class TestLean(unittest.TestCase):
    def warned(self, *args, **kwargs):
        """The lean that the warning gives, None without a warning"""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lean.warn_about_false_heights(*job(*args, **kwargs))
        found = WARNING.search(out.getvalue())
        self.assertEqual(found is None, out.getvalue() == "")
        return found and int(found.group(1))

    def test_heights_that_climb_tilt_the_model(self):
        for name, positions, opk in (("no angles", lines(), None),
                                     ("angles straight down", lines(), angles(0, 0)),
                                     ("narrow survey", lines(width=30), None)):
            with self.subTest(name):
                self.assertGreater(self.warned(positions, wrong_heights=CLIMB, opk=opk), 30)

    def test_way_out(self):
        self.assertIsNone(self.warned(lines(), wrong_heights=CLIMB, height=False))

    def test_level_survey(self):
        self.assertIsNone(self.warned(lines()))

    def test_survey_tilted_on_purpose(self):
        tilt = turn(40, [0, 1, 0])
        for name, positions in (("at one height", lines()), ("along a slope", lines() @ tilt.T)):
            for opk in (None, angles(0, 40)):
                with self.subTest(name, angles=opk is not None):
                    self.assertIsNone(self.warned(positions, tilt, opk=opk))

    def test_angles_of_the_photos_explain_the_lean(self):
        self.assertIsNone(self.warned(lines(), wrong_heights=CLIMB, opk=angles(0, 40)))

    def test_slope_with_cameras_straight_down(self):
        positions = lines()
        positions[:, 2] = 0.4 * positions[:, 0]
        self.assertIsNone(self.warned(positions))

    def test_facade(self):
        wall = turn(90, [0, 1, 0])
        for name, positions in (("wide", lines(width=30, length=60)), ("tall", lines(width=60, length=30))):
            for opk in (None, angles(0, 90)):
                with self.subTest(name, angles=opk is not None):
                    self.assertIsNone(self.warned(positions @ wall.T, wall, opk=opk))

    def test_no_warning_when_nothing_tells_the_cases_apart(self):
        for name, args in (("one line", dict(positions=lines(width=0), wrong_heights=lines()[:, 1])),
                           ("few photos", dict(positions=lines()[::12], wrong_heights=CLIMB[::12])),
                           ("coarse positions", dict(positions=lines(), wrong_heights=CLIMB, gps_noise=20))):
            with self.subTest(name):
                self.assertIsNone(self.warned(**args))

    def test_heights_that_hardly_matter(self):
        self.assertIsNone(self.warned(lines(), wrong_heights=0.1 * CLIMB, gps_noise=0.02))
        self.assertIsNone(self.warned(lines() / 1000, wrong_heights=CLIMB / 1000, gps_noise=0))

    def test_cameras_that_also_lean_without_the_heights(self):
        self.assertIsNone(self.warned(lines(), turn(-30, [0, 1, 0]), wrong_heights=CLIMB))
        self.assertIsNone(self.warned(lines(), turn(30, [0, 1, 0]), wrong_heights=CLIMB))

    def test_cameras_that_lean_to_different_sides(self):
        both_ways = np.array([turn(60 if i % 2 else -60, [0, 1, 0]) for i in range(PHOTOS)])
        self.assertIsNone(self.warned(lines(), both_ways, wrong_heights=CLIMB))


class Exported(Exception):
    """Raised after the export, in place of the steps that need images"""


class TestStage(unittest.TestCase):
    """The stage checks the reconstruction that it exports, and changes nothing"""

    def run_stage(self, wrong_heights, gcp=False):
        """:return the log and the exported reconstruction"""
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        tree = engine_types.ODM_Tree(folder)
        octx = OSFMContext(tree.opensfm)
        for name in ("exif", "features", "matches"):
            os.makedirs(octx.path(name))
        srs = CRS.from_epsg(32632)
        octx.write_reference_lla(500000, 4982950, srs.to_proj4())
        with open(octx.path("image_list.txt"), "w") as f:
            f.write("000.jpg\n")

        model, photos = job(lines(), wrong_heights=wrong_heights)
        data = DataSet(tree.opensfm)
        model.reference = data.load_reference()
        model.create_point("0", [50, 75, 100])
        data.save_reconstruction([model])
        tracks = pymap.TracksManager()
        for photo in photos:
            tracks.add_observation(photo.filename, "0", pymap.Observation(0, 0, 0.004, 0, 0, 0, 0))
        data.save_tracks_manager(tracks)

        reconstruction = engine_types.ODM_Reconstruction(photos)
        reconstruction.georef = engine_types.ODM_GeoRef(srs, 500000, 4982950)
        if gcp:
            path = os.path.join(folder, "gcp_list.txt")
            with open(path, "w") as f:
                f.write("EPSG:32632\n500050 4983025 100 10 10 000.jpg\n")
            reconstruction.gcp = GCPFile(path)

        args = config.config(["--project-path", folder, "--skip-report"])
        log = io.StringIO()
        with contextlib.redirect_stdout(log), mock.patch("shutil.move", side_effect=Exported), self.assertRaises(Exported):
            ODMOpenSfMStage("opensfm", args).process(args, {"tree": tree, "reconstruction": reconstruction})
        with open(tree.opensfm_geocoords_reconstruction) as f:
            return log.getvalue(), f.read()

    def test_warning_changes_no_result(self):
        log, result = self.run_stage(CLIMB)
        self.assertRegex(log, WARNING)
        with mock.patch.object(lean, "MIN_CAMERAS", PHOTOS + 1):
            unchecked_log, unchecked = self.run_stage(CLIMB)
        self.assertNotRegex(unchecked_log, WARNING)
        self.assertEqual(result, unchecked)

    def test_level_job(self):
        self.assertNotRegex(self.run_stage(0)[0], WARNING)

    def test_control_points_hold_the_model(self):
        self.assertNotRegex(self.run_stage(CLIMB, gcp=True)[0], WARNING)


if __name__ == "__main__":
    unittest.main()
