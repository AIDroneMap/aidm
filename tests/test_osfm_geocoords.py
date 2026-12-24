import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

import numpy as np
from pyproj import CRS, Transformer
from opensfm import pygeometry, pymap, types
from opensfm.actions import export_geocoords
from opensfm.dataset import DataSet

from modules import location, shots
from modules.osfm import OSFMContext

FLIGHT_HEIGHT = 100

# Longitude, latitude and height of the ground in the centre of a survey
CENTRAL_MERIDIAN = (9.0, 45.0, 100.0)
SITES = {
    "central meridian": CENTRAL_MERIDIAN,
    "zone edge": (11.9, 45.0, 100.0),
    "southern hemisphere": (-70.6, -33.4, 100.0),
    "high ground": (9.0, 45.0, 1500.0),
}
NADIR = 0
TILTED = 35


def camera_rotation(tilt, azimuth):
    """World to camera rotation of a camera that looks down, tilted towards an azimuth."""
    tilt, azimuth = np.radians([tilt, azimuth])
    forward = np.array([np.sin(tilt) * np.cos(azimuth), np.sin(tilt) * np.sin(azimuth), -np.cos(tilt)])
    right = np.array([np.sin(azimuth), -np.cos(azimuth), 0])
    return np.array([right, np.cross(forward, right), forward])


class Survey:
    """A synthetic survey of 1 km by 1 km, written as an OpenSfM project before the export."""

    def __init__(self, folder, site, tilt=NADIR, slope=0, camera_columns=slice(None)):
        lon, lat, height = site
        srs = location.utm_srs_from_ll(lon, lat)
        self.proj4 = srs.to_proj4()
        wgs84 = CRS.from_epsg(4979)
        x, y, _ = Transformer.from_crs(wgs84, srs, always_xy=True).transform(lon, lat, 0)
        self.offset = (int(x), int(y))
        self.octx = OSFMContext(folder)
        self.octx.write_reference_lla(self.offset[0], self.offset[1], self.proj4)
        with open(self.octx.path("image_list.txt"), "w") as f:
            f.write("unused.jpg\n")
        self.data = DataSet(folder)
        reference = self.data.load_reference()
        to_lla = Transformer.from_crs(srs, wgs84, always_xy=True).transform

        def grid(spacing, above_ground):
            steps = np.arange(-500, 501, spacing)
            east, north = [a.ravel() for a in np.meshgrid(steps, steps, indexing="ij")]
            on_map = np.column_stack([east, north, height + slope * east + above_ground])
            lon, lat, alt = to_lla(east + self.offset[0], north + self.offset[1], on_map[:, 2])
            return on_map, np.column_stack(reference.to_topocentric(lat, lon, alt))

        # The exact positions on the map, and the same positions in the local frame
        self.ground, self.points = grid(50, 0)
        columns = len(np.arange(-500, 501, 40))
        self.positions, self.origins = [
            a.reshape(columns, columns, 3)[camera_columns].reshape(-1, 3) for a in grid(40, FLIGHT_HEIGHT)]

        reconstruction = types.Reconstruction()
        reconstruction.reference = reference
        camera = pygeometry.Camera.create_perspective(0.8, 0, 0)
        camera.id = "camera"
        camera.width, camera.height = 4000, 3000
        reconstruction.add_camera(camera)
        for i, point in enumerate(self.points):
            reconstruction.create_point(str(i), point)

        # Each camera sees the points within 31 degrees of its axis, along the image sides.
        # A reconstruction holds no camera that sees nothing, so those are left out.
        self.rays = {}
        tracks_manager = pymap.TracksManager()
        for i, origin in enumerate(self.origins):
            shot_id = "%04d.jpg" % i
            rotation = camera_rotation(tilt, 90 * (i % 4))
            rays = np.dot(self.points - origin, rotation.T)
            seen = np.flatnonzero((rays[:, 2] > 0) & (np.abs(rays[:, :2]).max(axis=1) < 0.6 * rays[:, 2]))
            if len(seen) == 0:
                continue
            reconstruction.create_shot(shot_id, camera.id, self.pose(rotation, origin))
            self.rays[shot_id] = (seen, rays[seen])
            for track in seen:
                tracks_manager.add_observation(shot_id, str(track), pymap.Observation(0, 0, 1, 0, 0, 0, int(track)))
        self.data.save_reconstruction([reconstruction])
        self.data.save_tracks_manager(tracks_manager)

    @staticmethod
    def pose(rotation, origin):
        pose = pygeometry.Pose()
        pose.set_rotation_matrix(rotation)
        pose.set_origin(origin)
        return pose

    def export(self):
        self.octx.export_geocoords(self.proj4, self.offset)

    def exported(self):
        """The exported file as the next stages load it."""
        return self.data.load_reconstruction("reconstruction.geocoords.json")[0]

    def exported_json(self):
        with open(self.octx.path("reconstruction.geocoords.json")) as f:
            return json.load(f)[0]

    def triangulate(self):
        """Where the rays of the exported cameras meet, for every ground point."""
        a = np.zeros((len(self.points), 3, 3))
        b = np.zeros((len(self.points), 3))
        views = np.zeros(len(self.points), dtype=int)
        for shot in self.exported().shots.values():
            seen, rays = self.rays[shot.id]
            directions = np.dot(rays, shot.pose.get_rotation_matrix())
            directions /= np.linalg.norm(directions, axis=1)[:, None]
            across = np.eye(3) - directions[:, :, None] * directions[:, None, :]
            a[seen] += across
            b[seen] += np.dot(across, shot.pose.get_origin())
            views[seen] += 1
        visible = views > 1
        return visible, np.linalg.solve(a[visible], b[visible][:, :, None])[:, :, 0]


class TestExportGeocoords(unittest.TestCase):
    def survey(self, *args, **kwargs):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        return Survey(folder, *args, **kwargs)

    def assert_ground_in_place(self, survey, tolerance, min_visible=1.0):
        visible, ground = survey.triangulate()
        self.assertGreaterEqual(visible.mean(), min_visible)
        errors = np.abs(ground - survey.ground[visible])
        self.assertLess(np.hypot(errors[:, 0], errors[:, 1]).max(), tolerance)
        self.assertLess(errors[:, 2].max(), tolerance)

    def assert_points_in_place(self, survey, tolerance):
        loaded = survey.exported()
        self.assertEqual(set(loaded.points), {str(i) for i in range(len(survey.ground))})
        positions = np.array([loaded.points[str(i)].coordinates for i in range(len(survey.ground))])
        errors = np.abs(positions - survey.ground)
        self.assertLess(np.hypot(errors[:, 0], errors[:, 1]).max(), tolerance)
        self.assertLess(errors[:, 2].max(), tolerance)

    def test_flat_ground(self):
        for name, site in SITES.items():
            for tilt in (NADIR, TILTED):
                with self.subTest(site=name, tilt=tilt):
                    survey = self.survey(site, tilt)
                    survey.export()
                    self.assert_ground_in_place(survey, 0.01)
                    self.assert_points_in_place(survey, 0.001)

    def test_slope(self):
        for tilt in (NADIR, TILTED):
            with self.subTest(tilt=tilt):
                survey = self.survey((9.0, 45.0, 300.0), tilt, slope=0.25)
                survey.export()
                self.assert_ground_in_place(survey, 0.02)
                self.assert_points_in_place(survey, 0.001)

    def test_poses_survive_save_and_load(self):
        survey = self.survey(CENTRAL_MERIDIAN, TILTED)
        survey.export()
        exported = survey.exported_json()
        loaded = survey.exported()
        self.assertEqual(set(exported["shots"]), set(survey.rays))

        for shot_id, shot in exported["shots"].items():
            position = survey.positions[int(shot_id[:4])]
            instance = exported["rig_instances"][shot_id]
            self.assertEqual(shot["rotation"], instance["rotation"])
            self.assertEqual(shot["translation"], instance["translation"])

            # The file holds the exact horizontal position
            origin = shots.get_origin(shot)
            np.testing.assert_allclose(origin[:2], position[:2], atol=1e-5)

            pose = loaded.shots[shot_id].pose
            np.testing.assert_allclose(pose.get_origin(), origin, atol=1e-6)
            rotation = pose.get_rotation_matrix()
            np.testing.assert_allclose(np.dot(rotation, rotation.T), np.eye(3), atol=1e-12)
            self.assertAlmostEqual(np.linalg.det(rotation), 1)

    def test_multispectral_bands_share_the_pose(self):
        survey = self.survey(CENTRAL_MERIDIAN)
        survey.export()
        shutil.move(survey.octx.path("reconstruction.geocoords.json"), survey.octx.recon_file())
        primary = list(survey.rays)
        survey.octx.add_shots_to_reconstruction({p: [SimpleNamespace(filename="nir_" + p)] for p in primary})

        loaded = survey.data.load_reconstruction()[0]
        for p in primary:
            expected = loaded.rig_instances[p].pose
            for shot_id in (p, "nir_" + p):
                pose = loaded.shots[shot_id].pose
                np.testing.assert_array_equal(pose.get_origin(), expected.get_origin())
                np.testing.assert_array_equal(pose.get_rotation_matrix(), expected.get_rotation_matrix())

    def test_all_but_the_poses_and_point_coordinates_stay(self):
        survey = self.survey(SITES["zone edge"])
        with open(survey.octx.recon_file()) as f:
            topocentric = f.read()
        export_geocoords.run_dataset(survey.data, survey.proj4, False, False, True, False, "command.json", survey.offset)
        survey.export()

        with open(survey.octx.recon_file()) as f:
            self.assertEqual(f.read(), topocentric)
        with open(survey.octx.path("command.json")) as f:
            command = json.load(f)[0]
        exported = survey.exported_json()
        for reconstruction in (command, exported):
            for group in ("shots", "rig_instances"):
                for item in reconstruction[group].values():
                    self.assertEqual(len(item.pop("rotation")), 3)
                    self.assertEqual(len(item.pop("translation")), 3)
            for point in reconstruction["points"].values():
                self.assertEqual(len(point.pop("coordinates")), 3)
        self.assertEqual(exported, command)

    def test_submodels_fit_together(self):
        # Two halves of one job, with the cameras of three columns in both
        site = (9.0, 45.0, 300.0)
        halves = [self.survey(site, slope=0.25, camera_columns=columns)
                  for columns in (slice(None, 14), slice(11, None))]
        ground = []
        for half in halves:
            half.export()
            self.assert_ground_in_place(half, 0.02, min_visible=0.5)
            self.assert_points_in_place(half, 0.001)
            visible, positions = half.triangulate()
            on_map = np.full(half.ground.shape, np.nan)
            on_map[visible] = positions
            ground.append(on_map)

        shared = ~np.isnan(ground[0] - ground[1]).any(axis=1)
        self.assertTrue(shared.any())
        self.assertLess(np.abs(ground[0] - ground[1])[shared].max(), 0.02)


if __name__ == '__main__':
    unittest.main()
