"""
What a job does with photos that have no position, or a position without a
height: those of a camera without a GPS fix, which often writes latitude 0,
longitude 0, and those without any GPS tag. The photos are small images with
invented metadata.
"""
import contextlib
import datetime
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

import piexif
import yaml

from modules import config, system, types
from modules.multispectral import compute_irradiance
from modules.osfm import OSFMContext
from opensfm.dataset import DataSet
from opensfm.pairs_selection import match_candidates_from_metadata
from stages.dataset import ODMLoadDatasetStage
from stages.odm_dem import ODMDEMStage
from stages.odm_meshing import ODMeshingStage
from stages.splitmerge import ODMSplitStage
from test_xmp import build_xmp_packet, load_photo, make_exif

ITALY, UNITED_STATES, BRAZIL = (45.0, 9.0), (40.0, -83.0), (-23.0, -46.0)
NO_FIX = (0.0, 0.0)

LEFT_OUT = re.compile(r"Leaving out (\d+) of (\d+) photos.*geo\.txt")
REFUSED = "Could not perform split-merge"


class StopHere(Exception):
    """Raised in place of the first command of a stage."""


class PhotosTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.projects = 0
        self.new_project()

    def new_project(self):
        self.projects += 1
        self.project = os.path.join(self.tmp, "p%d" % self.projects, "project")
        self.images = os.path.join(self.project, "images")
        os.makedirs(self.images)

    def photo(self, name, place=ITALY, step=0, **tags):
        """
        A photo with DJI tags that looks straight down
        :param place latitude and longitude, None for a photo without GPS tags
        :param step number of steps of 11 m to the north of the place
        :param tags more XMP tags, None to leave one out
        """
        xmp = {"drone-dji:GimbalYawDegree": 90, "drone-dji:GimbalPitchDegree": -90, "drone-dji:GimbalRollDegree": 0}
        if place is not None:
            xmp.update({"drone-dji:Latitude": place[0] + step * 0.0001, "drone-dji:Longitude": place[1],
                        "drone-dji:AbsoluteAltitude": 160})
        xmp.update({k.replace("_", ":", 1): v for k, v in tags.items()})
        xmp = {k: v for k, v in xmp.items() if v is not None}
        return load_photo(self.images, name, build_xmp_packet((xmp, {})), make_exif("DJI", "Example"))

    def args(self, *options):
        args = config.config(["--project-path", os.path.dirname(self.project), *options, "project"])
        args.project_path = self.project
        return args

    def load(self, args):
        """Run the dataset stage on the images in the order of their names, return its outputs and its log"""
        outputs, log, listdir = {}, io.StringIO(), os.listdir
        with contextlib.redirect_stdout(log), \
             mock.patch.object(os, "listdir", side_effect=lambda *args: sorted(listdir(*args))):
            ODMLoadDatasetStage("dataset", args).process(args, outputs)
        return outputs, log.getvalue()

    def set_up_opensfm(self, *options):
        """Run the dataset stage and write the OpenSfM project"""
        args = self.args(*options)
        outputs, _ = self.load(args)
        reconstruction = outputs["reconstruction"]
        octx = OSFMContext(os.path.join(self.project, "opensfm"))
        octx.setup(args, self.images, reconstruction.photos, reconstruction)
        octx.photos_to_metadata(reconstruction.photos, False, 0, 10.0)
        return reconstruction, octx

    def read(self, *path):
        with open(os.path.join(self.project, *path)) as f:
            return f.read()


class TestNoGPSFix(PhotosTestCase):
    def reference(self, place, position_without_fix=None):
        """The map zone, the offset and the reference of a survey of 8 photos"""
        self.new_project()
        for i in range(8):
            self.photo("b%d.jpg" % i, place, step=i)
        if position_without_fix is not None:
            self.photo(position_without_fix, NO_FIX)

        _, octx = self.set_up_opensfm()
        opensfm = DataSet(octx.opensfm_project_path)
        os.rename(octx.path("reference_lla.json"), octx.path("reference_of_the_engine.json"))
        opensfm.init_reference()
        with open(octx.path("reference_of_the_engine.json")) as f:
            engine_reference = json.load(f)
        own = opensfm.load_reference()
        return self.read("odm_georeferencing", "coords.txt").split("\n")[:2], engine_reference, (own.lat, own.lon)

    def test_photo_without_fix_does_not_move_the_map(self):
        for name, place, zone in (("Italy", ITALY, "32N"), ("United States", UNITED_STATES, "17N"), ("Brazil", BRAZIL, "23S")):
            expected = self.reference(place)
            self.assertEqual(expected[0][0], "WGS84 UTM " + zone)
            for order, filename in (("first", "a.jpg"), ("last", "c.jpg")):
                with self.subTest(place=name, order=order):
                    self.assertEqual(self.reference(place, filename), expected)

    def test_job_without_any_fix_runs_as_a_job_without_positions(self):
        results = []
        for place in (NO_FIX, None):
            self.new_project()
            for i in range(15):
                self.photo("%02d.jpg" % i, place)
            reconstruction, octx = self.set_up_opensfm()
            self.assertFalse(reconstruction.is_georeferenced())
            opensfm = DataSet(octx.opensfm_project_path)
            images = opensfm.images()
            exifs = {i: opensfm.load_exif(i) for i in images}
            pairs, _ = match_candidates_from_metadata(images, images, exifs, opensfm, {})
            self.assertEqual(len(pairs), 15 * 14 // 2)
            results.append((yaml.safe_load(self.read("opensfm", "config.yaml")), exifs, sorted(pairs)))
        self.assertEqual(results[0], results[1])

    def test_log_names_the_photo(self):
        exif_zero = {piexif.GPSIFD.GPSLatitudeRef: b"N", piexif.GPSIFD.GPSLatitude: ((0, 1), (0, 1), (0, 1)),
                     piexif.GPSIFD.GPSLongitudeRef: b"E", piexif.GPSIFD.GPSLongitude: ((0, 1), (0, 1), (0, 1))}
        self.photo("a.jpg", NO_FIX)
        load_photo(self.images, "b.jpg", build_xmp_packet(({}, {})), make_exif("Example", "Example", exif_zero))
        # The position of the XMP tags counts, and this one is real
        real = {"drone-dji:Latitude": 45.0, "drone-dji:Longitude": 9.0}
        load_photo(self.images, "c.jpg", build_xmp_packet((real, {})), make_exif("DJI", "Example", exif_zero))
        self.photo("d.jpg", (0.0, 9.0))
        self.photo("e.jpg", (45.0, 0.0))

        outputs, log = self.load(self.args())
        self.assertEqual(re.findall(r"(\S+) has no GPS fix .* counts as a photo without a position", log), ["a.jpg", "b.jpg"])
        self.assertEqual([p.has_geo() for p in outputs["reconstruction"].photos], [False, False, True, True, True])

    def test_geo_file_gives_a_position(self):
        for i, place in enumerate((NO_FIX, ITALY, ITALY)):
            self.photo("%d.jpg" % i, place)
        with open(os.path.join(self.project, "geo.txt"), "w") as f:
            f.write("EPSG:4326\n0.jpg 9.001 45.001 170\n1.jpg 0 0 0\n")

        photos = self.load(self.args())[0]["reconstruction"].photos
        self.assertAlmostEqual(photos[0].latitude, 45.001)
        self.assertAlmostEqual(photos[0].longitude, 9.001)
        self.assertEqual(photos[0].altitude, 170)
        self.assertTrue(photos[0].has_opk())
        self.assertFalse(photos[1].has_geo())
        self.assertFalse(photos[1].has_opk())
        self.assertAlmostEqual(photos[2].latitude, 45.0)

    def test_sun_sensor_is_not_used_without_a_position(self):
        time = datetime.datetime(2026, 6, 1, 10, tzinfo=datetime.timezone.utc).timestamp() * 1000
        for place, sun_counts in ((ITALY, True), (NO_FIX, False), (None, False)):
            with self.subTest(place=place):
                photo = self.photo("a.jpg", place, **{"Camera_SunSensor": 30000})
                photo.utc_time = time
                self.assertEqual(compute_irradiance(photo) != 1.0, sun_counts)


class TestAltitudeConfig(PhotosTestCase):
    def opensfm_config(self):
        self.set_up_opensfm()
        return yaml.safe_load(self.read("opensfm", "config.yaml"))

    def test_photo_without_position_keeps_altitude_alignment(self):
        for place, tags in ((None, {}),
                            (None, {"drone-dji_AbsoluteAltitude": 0}),
                            (NO_FIX, {"drone-dji_AbsoluteAltitude": 0})):
            with self.subTest(place=place, tags=tags):
                self.new_project()
                for i in range(8):
                    self.photo("b%d.jpg" % i, ITALY, step=i)
                self.photo("untagged.jpg", place, **tags)
                cfg = self.opensfm_config()
                self.assertIs(cfg.get("use_altitude_tag"), True)
                self.assertEqual(cfg["align_method"], "auto")

    def test_all_positioned_photos_with_altitude_keep_altitude_alignment(self):
        for i in range(8):
            self.photo("b%d.jpg" % i, ITALY, step=i)
        cfg = self.opensfm_config()
        self.assertIs(cfg.get("use_altitude_tag"), True)
        self.assertEqual(cfg["align_method"], "auto")

    def test_job_without_any_position_disables_altitude_alignment(self):
        for place in (None, NO_FIX):
            with self.subTest(place=place):
                self.new_project()
                for i in range(8):
                    self.photo("b%d.jpg" % i, place)
                cfg = self.opensfm_config()
                self.assertNotIn("use_altitude_tag", cfg)
                self.assertEqual(cfg["align_method"], "orientation_prior")


class TestPhotosWithoutHeight(PhotosTestCase):
    # What a camera without a height writes: no tag, or 0
    NO_HEIGHT = (None, 0)
    WIDE = 1000.0

    def survey(self, count, heights):
        """Photos in a row from south to north, at a height of 100 m plus their number where heights names no other"""
        self.new_project()
        for i in range(count):
            self.photo("%02d.jpg" % i, ITALY, step=i, **{"drone-dji_AbsoluteAltitude": heights.get(i, 100 + i)})

    def heights(self, *options):
        """
        Write the OpenSfM project
        :return the height and the vertical accuracy that OpenSfM gets for each photo, by file name
        """
        self.reconstruction, octx = self.set_up_opensfm("--gps-accuracy", "3", *options)
        cfg = yaml.safe_load(self.read("opensfm", "config.yaml"))
        self.assertEqual(cfg["align_method"], "auto")
        self.assertIs(cfg["use_altitude_tag"], True)
        gps = {p.filename: DataSet(octx.opensfm_project_path).load_exif(p.filename)["gps"] for p in self.reconstruction.photos}
        for values in gps.values():
            self.assertEqual((values["latitude_std"], values["longitude_std"]), (3, 3))
        return {name: (values["altitude"], values["altitude_std"]) for name, values in gps.items()}

    def test_photo_takes_the_height_of_the_nearest(self):
        # The last case has more than 5 percent of its photos without a height
        for missing, nearest in (({0}, {0: 101}), ({9}, {9: 108}), ({0, 1, 2, 9}, {0: 103, 1: 103, 2: 103, 9: 108})):
            for no_height in self.NO_HEIGHT:
                with self.subTest(missing=missing, no_height=no_height):
                    self.survey(10, {i: no_height for i in missing})
                    expected = {"%02d.jpg" % i: (nearest[i], self.WIDE) if i in missing else (100 + i, 3) for i in range(10)}
                    self.assertEqual(self.heights(), expected)
                    # The photo itself does not claim the height
                    database = {p["filename"]: p["altitude"] for p in json.loads(self.read("images.json"))}
                    self.assertEqual({database["%02d.jpg" % i] for i in missing}, {no_height})

    def test_nearest_is_measured_in_metres(self):
        # At 60 degrees north, 0.00015 degrees to the east are 8 m and 0.0001 to the north 11 m
        self.photo("a.jpg", (60.0, 9.0), **{"drone-dji_AbsoluteAltitude": None})
        self.photo("east.jpg", (60.0, 9.00015), **{"drone-dji_AbsoluteAltitude": 120})
        self.photo("north.jpg", (60.0001, 9.0), **{"drone-dji_AbsoluteAltitude": 130})
        self.assertEqual(self.heights()["a.jpg"], (120, self.WIDE))

    def test_height_of_a_photo_without_a_position_is_not_taken(self):
        self.survey(4, {0: None})
        self.photo("untagged.jpg", None, **{"drone-dji_AbsoluteAltitude": 500})
        _, octx = self.set_up_opensfm()
        data = DataSet(octx.opensfm_project_path)
        self.assertEqual(data.load_exif("00.jpg")["gps"]["altitude"], 101)
        self.assertEqual(data.load_exif("untagged.jpg")["gps"], {})

    def test_job_without_any_height_starts_at_zero(self):
        for no_height in self.NO_HEIGHT:
            with self.subTest(no_height=no_height):
                self.survey(8, {i: no_height for i in range(8)})
                self.assertEqual(set(self.heights().values()), {(0, 3)})

    def test_height_offset_is_no_height(self):
        for no_height in self.NO_HEIGHT:
            with self.subTest(no_height=no_height):
                self.survey(4, {0: no_height})
                self.assertEqual(self.heights("--gps-z-offset", "-40"), {
                    "00.jpg": (61, self.WIDE), "01.jpg": (61, 3), "02.jpg": (62, 3), "03.jpg": (63, 3)})
                self.survey(4, {i: no_height for i in range(4)})
                self.assertEqual(set(self.heights("--gps-z-offset", "-40").values()), {(-40, 3)})

    def test_every_band_counts(self):
        # Only the second band of the first capture has a height
        for capture in range(6):
            for band, height in (("Green", None if capture == 0 else 100 + capture), ("Red", 100 + capture)):
                self.photo("%02d_%s.jpg" % (capture, band), ITALY, step=capture,
                           **{"Camera_BandName": band, "drone-dji_CaptureUUID": "capture-%d" % capture,
                              "drone-dji_AbsoluteAltitude": height})
        heights = self.heights()
        self.assertEqual(len(self.reconstruction.multi_camera), 2)
        self.assertEqual(heights.pop("00_Green.jpg"), (100, self.WIDE))
        self.assertEqual(heights, {"%02d_%s.jpg" % (c, b): (100 + c, 3)
                                   for c in range(6) for b in ("Green", "Red") if (c, b) != (0, "Green")})

    def test_metadata_does_not_change_when_every_photo_has_a_height(self):
        self.survey(8, {})
        reconstruction, octx = self.set_up_opensfm()
        for photo in reconstruction.photos:
            self.assertEqual(self.read("opensfm", "exif", photo.filename + ".exif"),
                             json.dumps(photo.to_opensfm_exif(False, 0, 10.0), indent=4))


class TestLeftOutOfASplit(PhotosTestCase):
    def split(self, *options):
        """
        Run the dataset stage and the split stage up to its first OpenSfM command
        :return the photos given to OpenSfM, the reconstruction and the log
        """
        args = self.args(*options)
        outputs, _ = self.load(args)
        log = io.StringIO()
        with contextlib.redirect_stdout(log), \
             mock.patch.object(OSFMContext, "run", side_effect=StopHere), self.assertRaises(StopHere):
            ODMSplitStage("split", args).process(args, outputs)
        images = [os.path.basename(line) for line in self.read("opensfm", "image_list.txt").split()]
        return sorted(images), outputs["reconstruction"], log.getvalue()

    def test_whole_capture_is_left_out(self):
        # Every band misses one position, each in another capture
        for capture in range(12):
            for band, missing in (("Green", 3), ("Red", 5)):
                self.photo("%02d_%s.jpg" % (capture, band), None if capture == missing else ITALY, step=capture,
                           **{"Camera_BandName": band, "drone-dji_CaptureUUID": "capture-%d" % capture})
        images, reconstruction, log = self.split("--split", "4")

        kept = [c for c in range(12) if c not in (3, 5)]
        self.assertEqual(images, ["%02d_Green.jpg" % c for c in kept])
        self.assertEqual({b["name"]: sorted(p.filename for p in b["photos"]) for b in reconstruction.multi_camera},
                         {band: ["%02d_%s.jpg" % (c, band) for c in kept] for band in ("Green", "Red")})
        self.assertEqual(len(reconstruction.photos), 20)
        self.assertEqual(LEFT_OUT.search(log).groups(), ("4", "24"))

    def test_image_groups(self):
        for i in range(10):
            self.photo("%d.jpg" % i, NO_FIX if i == 0 else ITALY, step=i)
        with open(os.path.join(self.project, "image_groups.txt"), "w") as f:
            f.writelines("%d.jpg %s\n" % (i, "AB"[i % 2]) for i in range(10))
        images, _, log = self.split()
        self.assertEqual(images, ["%d.jpg" % i for i in range(1, 10)])
        self.assertEqual(LEFT_OUT.search(log).groups(), ("1", "10"))

    def test_tile_limit(self):
        def limit(stage, name, *options):
            args = self.args(*options)
            outputs = {"tree": types.ODM_Tree(self.project), "reconstruction": reconstruction, "large": False}
            for path in (outputs["tree"].odm_georeferencing_model_laz, outputs["tree"].filtered_point_cloud):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
            with mock.patch.object(system, "run", side_effect=StopHere) as run, self.assertRaises(StopHere):
                stage(name, args, max_vertex=1, oct_tree=1, samples=1, point_weight=1, max_concurrency=1).process(args, outputs)
            return int(re.search(r"--max-tiles (\d+)", run.call_args[0][0]).group(1))

        for place in (NO_FIX, None):
            for missing, expected in ((0, 0), (2, 0), (3, 10), (20, 10)):
                with self.subTest(place=place, missing=missing):
                    reconstruction = types.ODM_Reconstruction(
                        [self.photo("%02d.jpg" % i, place) if i < missing else self.photo("%02d.jpg" % i, ITALY, step=i)
                         for i in range(20)])
                    self.assertEqual(limit(ODMDEMStage, "odm_dem", "--dsm", "--ignore-gsd"), expected)
                    self.assertEqual(limit(ODMeshingStage, "odm_meshing", "--skip-3dmodel", "--ignore-gsd"), expected)


@unittest.skipUnless(hasattr(os, "fork"), "the engine of these tests needs fork")
class TestSplitJob(unittest.TestCase):
    """Whole jobs, with small programs in place of those that need real images"""
    OPTIONS = ("--split", "5")

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def engine(self, name, count, without=0, position=None, before_start=None):
        """A project of images of which the first ones have no position"""
        from resume_engine import Engine, make_project
        project = make_project(os.path.join(self.tmp, name, "project"), images=count)
        for i in range(without):
            path = os.path.join(project, "images", "img_%d.jpg" % i)
            exif = piexif.load(path)
            if position is None:
                exif["GPS"] = {}
            else:
                for tag in (piexif.GPSIFD.GPSLatitude, piexif.GPSIFD.GPSLongitude):
                    exif["GPS"][tag] = ((position, 1), (0, 1), (0, 1))
            piexif.insert(piexif.dump(exif), path)
        return Engine(project, before_start=before_start)

    def start(self, engine, *options, code=0):
        self.assertEqual(engine.start(*self.OPTIONS, *options), code, engine.log[-3000:])

    def results(self, engine):
        from resume_engine import tree
        return {k: v for k, v in tree(engine.project).items() if k not in ("images.json", "img_list.txt", "image_files.json")}

    def test_split_job_is_the_job_without_the_photo(self):
        reference = self.engine("reference", 10)
        os.remove(os.path.join(reference.project, "images", "img_0.jpg"))
        self.start(reference)
        self.assertIsNone(LEFT_OUT.search(reference.log))

        for name, position in (("no fix", 0), ("no tags", None)):
            with self.subTest(photo=name):
                engine = self.engine(name, 10, without=1, position=position)
                self.start(engine)
                self.assertIn("create_submodels", engine.work)
                self.assertEqual(LEFT_OUT.search(engine.log).groups(), ("1", "10"))
                self.assertEqual(self.results(engine), self.results(reference))

                # The next start makes the same choice
                self.start(engine)
                self.assertEqual(engine.work, [])
                self.assertEqual(self.results(engine), self.results(reference))

    def test_split_job_goes_on_after_a_failure(self):
        engine = self.engine("failed", 10, without=1, position=0)
        engine.fail_at = "align"
        self.assertNotEqual(engine.start(*self.OPTIONS), 0)
        engine.fail_at = None
        self.start(engine)
        self.assertNotIn("detect_features", engine.work)

        reference = self.engine("undisturbed", 10, without=1, position=0)
        self.start(reference)
        self.assertEqual(self.results(engine), self.results(reference))

    def test_more_photos_without_a_position_are_all_used(self):
        for name, position in (("no fix", 0), ("no tags", None)):
            with self.subTest(photos=name):
                engine = self.engine(name, 10, without=2, position=position)
                self.start(engine)
                self.assertNotIn("create_submodels", engine.work)
                self.assertIn(REFUSED, engine.log)
                self.assertIsNone(LEFT_OUT.search(engine.log))
                with open(os.path.join(engine.project, "opensfm", "image_list.txt")) as f:
                    self.assertEqual(len(f.readlines()), 10)

    def test_finished_job_of_an_earlier_version_is_not_split_halfway(self):
        def refuse_as_before():
            types.ODM_Reconstruction.has_mostly_geotagged_photos = types.ODM_Reconstruction.has_geotagged_photos

        engine = self.engine("earlier", 10, without=1, before_start=refuse_as_before)
        self.start(engine)
        self.assertNotIn("create_submodels", engine.work)

        engine.before_start = None
        self.start(engine, "--rerun-from", "odm_orthophoto")
        self.assertIn(REFUSED, engine.log)
        self.assertEqual(engine.work, ["odm_orthophoto", "odm_report", "odm_postprocess"])

        self.start(engine, "--rerun-from", "split")
        self.assertIn("create_submodels", engine.work)


if __name__ == "__main__":
    unittest.main()
