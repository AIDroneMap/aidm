import json
import tempfile
import time
import unittest
import os
import shutil
from types import SimpleNamespace
from unittest import mock

from modules import log
from modules import system
from modules.gcp import GCPFile
from modules.types import ODM_Reconstruction
from test_photos_without_position import PhotosTestCase


class TestGcp(unittest.TestCase):
    def setUp(self):
        if os.path.exists("tests/assets/output"):
            shutil.rmtree("tests/assets/output")
        os.makedirs("tests/assets/output")
        # pass

    def test_utm_north(self):
        gcp = GCPFile("tests/assets/gcp_utm_north_valid.txt")
        self.assertTrue(gcp.exists())
        self.assertEqual(gcp.wgs84_utm_zone(), "WGS84 UTM 16N")
    
    def test_latlon_south(self):
        gcp = GCPFile("tests/assets/gcp_latlon_south.txt")
        self.assertTrue(gcp.exists())
        self.assertEqual(gcp.wgs84_utm_zone(), "WGS84 UTM 48S")
    
    def test_latlon(self):
        gcp = GCPFile("tests/assets/gcp_latlon_valid.txt")
        self.assertTrue(gcp.exists())
        self.assertEqual(gcp.wgs84_utm_zone(), "WGS84 UTM 16N")

    def test_utm_conversion(self):
        gcp = GCPFile("tests/assets/gcp_latlon_valid.txt")
        copy = GCPFile(gcp.create_utm_copy("tests/assets/output/gcp_utm.txt"))
        self.assertTrue(copy.exists())
        self.assertEqual(copy.raw_srs, "WGS84 UTM 16N")
        self.assertEqual(copy.get_entry(0).x, 609865.7077054137)
        self.assertEqual(copy.get_entry(0).y, 4950688.361817497)
    
    def test_utm_conversion_feet(self):
        gcp = GCPFile("tests/assets/gcp_michigan_feet_valid.txt")
        copy = GCPFile(gcp.create_utm_copy("tests/assets/output/gcp_utm_z.txt"))
        self.assertTrue(copy.exists())
        self.assertEqual(copy.raw_srs, "WGS84 UTM 16N")
        self.assertEqual(round(copy.get_entry(0).x, 3), 609925.818)
        self.assertEqual(round(copy.get_entry(0).y, 3), 4950688.772)
        self.assertEqual(round(copy.get_entry(0).z, 3), 563.199)

    def test_filtered_copy(self):
        gcp = GCPFile('tests/assets/gcp_latlon_valid.txt')
        self.assertTrue(gcp.exists())
        self.assertEqual(gcp.entries_count(), 2)
        copy = GCPFile(gcp.make_filtered_copy('tests/assets/output/filtered_copy.txt', 'tests/assets/images', min_images=1))
        self.assertTrue(copy.exists())
        self.assertEqual(copy.entries_count(), 1)

    def test_filtered_copy_with_brackets_in_folder_name(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bracket_images = os.path.join(tmp.name, "Vigna [2]", "images")
        neighbour_images = os.path.join(tmp.name, "Vigna 2", "images")
        os.makedirs(bracket_images)
        os.makedirs(neighbour_images)
        open(os.path.join(bracket_images, "DJI_0002.JPG"), "w").close()
        open(os.path.join(neighbour_images, "DJI_0003.JPG"), "w").close()

        gcp_path = os.path.join(tmp.name, "gcp_list.txt")
        with open(gcp_path, "w") as f:
            f.write("+proj=longlat +ellps=WGS84 +datum=WGS84 +no_defs\n")
            f.write("-85.61322729531112 44.701151842605441 150.5 1331 350 DJI_0002.JPG\n")
            f.write("-85.612848642726888 44.701023803183617 151.5 1331 350 DJI_0003.JPG\n")

        out_path = os.path.join(tmp.name, "filtered.txt")
        copy = GCPFile(GCPFile(gcp_path).make_filtered_copy(out_path, bracket_images, min_images=1))
        self.assertTrue(copy.exists())
        self.assertEqual([entry.filename for entry in copy.iter_entries()], ["DJI_0002.JPG"])

    def test_null_gcp(self):
        gcp = GCPFile(None)
        self.assertFalse(gcp.exists())

    def test_gcp_extras(self):
        gcp = GCPFile('tests/assets/gcp_extras.txt')
        self.assertEqual(gcp.get_entry(0).extras, 'gcp1')

        copy = GCPFile(gcp.create_utm_copy("tests/assets/output/gcp_utm_no_extras.txt", include_extras=False))
        self.assertTrue(copy.exists())
        self.assertEqual(copy.get_entry(0).extras, '')


MICHIGAN_US_FEET = ("+proj=lcc +lat_0=43.3166666666667 +lon_0=-84.3666666666667 +lat_1=44.1833333333333 +lat_2=45.7 "
                    "+x_0=5999999.999976 +y_0=0 +datum=NAD83 +no_defs +units=us-ft")

# Coordinate system, two points as the user gives them, the same points as the
# job converts them, and the unit that the warning names. The converted points
# are the output of the engine before it had the warning.
HEIGHT_UNITS = {
    "metres": (
        "EPSG:32616",
        ("609885.99 4950792.15 330.5", "609887.76 4950721.13 328.0"),
        ("609885.99 4950792.15 330.5", "609887.76 4950721.13 328.0"),
        None),
    "international feet": (
        "EPSG:2251",
        ("26607463.84 -26474.59 330.5", "26607469.79 -26707.72 328.0"),
        ("609885.9847939217 4950792.151803021 330.5", "609887.7642019489 4950721.130696169 328.0"),
        "foot (0.3048 m)"),
    "US survey feet": (
        "EPSG:2267",
        ("5217748.86 3753517.79 330.5", "5217780.74 3753284.12 328.0"),
        ("609885.9870622872 4950792.153335104 330.5", "609887.7656965265 4950721.131500959 328.0"),
        "US survey foot (0.3048006 m)"),
    "US survey feet, proj4": (
        MICHIGAN_US_FEET,
        ("19360979.39 507565.41 330.5", "19360977.68 507332.3 328.0"),
        ("609885.9840078903 4950792.15186237 330.5", "609887.7641655895 4950721.13248553 328.0"),
        "US survey foot (0.3048006 m)"),
    "longitude and latitude": (
        "EPSG:4326",
        ("-85.611015 44.70272 330.5", "-85.611122 44.701762 328.0"),
        ("610038.0040111683 4950865.542627655 330.5", "610031.3421473979 4950758.981593244 328.0"),
        None),
    "metres, heights in feet that PROJ converts": (
        "EPSG:32616+6360",
        ("609885.99 4950792.15 330.5", "609887.76 4950721.13 328.0"),
        ("609885.99 4950792.15 100.73660147320294", "609887.76 4950721.13 99.9745999491999"),
        None),
    "feet, heights in feet that PROJ converts": (
        "EPSG:2251+6360",
        ("26607463.84 -26474.59 330.5", "26607469.79 -26707.72 328.0"),
        ("609885.9847939217 4950792.151803021 100.73660147320294", "609887.7642019489 4950721.130696169 99.9745999491999"),
        None),
    "feet, heights in metres": (
        "EPSG:2251+5703",
        ("26607463.84 -26474.59 330.5", "26607469.79 -26707.72 328.0"),
        ("609885.9847939217 4950792.151803021 330.5", "609887.7642019489 4950721.130696169 328.0"),
        None),
    "feet, heights in feet that PROJ keeps": (
        "EPSG:8701",
        ("7533689.75 6133468.66 330.5", "7533793.19 6132995.62 328.0"),
        ("609902.0840895424 4950860.434584546 330.5", "609887.7644071693 4950721.132791851 328.0"),
        "foot (0.3048 m)"),
    "longitude and latitude, heights in feet that PROJ keeps": (
        "EPSG:7406",
        ("-85.611069 44.702721 330.5", "-85.611176 44.701764 328.0"),
        ("610037.9924469083 4950865.505473159 330.5", "610031.3283160875 4950759.055795885 328.0"),
        "US survey foot (0.3048006 m)"),
}


class TestGcpHeightUnit(unittest.TestCase):
    """The log says when heights count as meters in a file with another unit"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def georeference(self, header, lines, rerun=True, force_gps=False):
        """Run the step of the dataset stage. Returns the converted file and the warnings about the unit"""
        gcp_path, coords, converted, geo = [os.path.join(self.root, f) for f in
                                            ("gcp_list.txt", "coords.txt", "gcp_list_utm.txt", "geo.txt")]
        with open(gcp_path, "w") as f:
            f.write("\n".join([header] + lines) + "\n")

        photos = [SimpleNamespace(filename=name, band_name="RGB", band_index=0) for name in ("a.JPG", "b 1.JPG")]
        with mock.patch.object(log, "WARNING") as warning:
            ODM_Reconstruction(photos).georeference_with_gcp(gcp_path, coords, converted, geo, rerun=rerun, force_gps=force_gps)

        with open(converted, "rb") as f:
            return f.read(), [c.args[0] for c in warning.call_args_list if "read as meters" in c.args[0]]

    def test_every_kind_of_file(self):
        for name, (header, points, converted_points, unit) in HEIGHT_UNITS.items():
            with self.subTest(name):
                converted, warnings = self.georeference(
                    header, ["%s 10 20 %s" % (p, image) for p in points for image in ("a.JPG", "b%201.JPG")])

                expected = ["WGS84 UTM 16N"]
                expected += ["%s 10.0 20.0 %s" % (p, image) for p in converted_points for image in ("a.JPG", "b%201.JPG")]
                self.assertEqual(converted, ("\n".join(expected) + "\n").encode())

                self.assertEqual(warnings, [] if unit is None else [
                    "The coordinate system of the GCP file uses the unit %s, but the heights in the file are read as "
                    "meters. Control points with a height: 2. Give the heights in meters, and leave the other "
                    "coordinates as they are." % unit])

    def test_counts_only_points_of_the_job_that_have_a_height(self):
        x, y = "19360979.39", "507565.41"
        without_height = "%s %s nan 10 20 a.JPG" % (x, y)
        not_in_job = "%s %s 101 10 20 other.JPG" % (x, y)

        _, warnings = self.georeference(
            MICHIGAN_US_FEET, [without_height, not_in_job, "%s %s 100 10 20 a.JPG" % (x, y)], force_gps=True)
        self.assertEqual(len(warnings), 1)
        self.assertIn("Control points with a height: 1.", warnings[0])

        _, warnings = self.georeference(MICHIGAN_US_FEET, [without_height, not_in_job], force_gps=True)
        self.assertEqual(warnings, [])

    def test_next_start_does_not_warn_again(self):
        lines = ["26607463.84 -26474.59 330.5 10 20 a.JPG"]
        self.assertEqual(len(self.georeference("EPSG:2251", lines)[1]), 1)
        self.assertEqual(self.georeference("EPSG:2251", lines, rerun=False)[1], [])


    def test_point_without_a_height_keeps_its_position(self):
        for name, (header, points, converted_points, _) in HEIGHT_UNITS.items():
            with self.subTest(name):
                without_height, with_height = points[0].rsplit(" ", 1)[0] + " nan", points[1]
                converted, _ = self.georeference(header, ["%s 10 20 a.JPG" % p for p in (without_height, with_height)],
                                                 force_gps=True)

                entries = [line.split() for line in converted.decode().split("\n")[1:-1]]
                self.assertEqual([e[2] for e in entries], ["nan", converted_points[1].split()[2]])
                for entry, expected in zip(entries, converted_points):
                    for value, right in zip(entry[:2], expected.split()):
                        # A height can move the position, by less than a millimeter here
                        self.assertAlmostEqual(float(value), float(right), delta=0.001)

                # The offsets of the job come from all points
                positions = [[float(v) for v in p.split()[:2]] for p in converted_points]
                with open(os.path.join(self.root, "coords.txt")) as f:
                    self.assertEqual(f.read().split("\n")[1],
                                     "%d %d" % tuple(round(sum(axis) / 2) for axis in zip(*positions)))

                exported = os.path.join(self.root, "ground_control_points.json")
                photo = SimpleNamespace(filename="a.JPG", width=100, height=50)
                GCPFile(os.path.join(self.root, "gcp_list_utm.txt")).export_opensfm_json(exported, [photo])
                with open(exported) as f:
                    first, second = [p["position"] for p in json.load(f)["points"]]
                self.assertNotIn("altitude", first)
                self.assertAlmostEqual(second["altitude"], float(converted_points[1].split()[2]), places=3)


class TestGcpWithoutHeight(PhotosTestCase):
    """What the dataset stage does with control points that have no height"""

    # East and north of points in the photos, by coordinate system
    POSITIONS = {
        "WGS84 UTM 32N": ["%d 4983436" % (500000 + 10 * i) for i in range(10)],
        "EPSG:4326": ["9.000%d 45.0" % i for i in range(10)],
    }

    def job(self, header, points, *options):
        """
        Run the dataset stage on three photos
        :param points (index of the position, height, name), each marked on every photo
        :return names of the points in the converted file and in the file for OpenSfM, and the log
        """
        self.new_project()
        photos = ["a.jpg", "b.jpg", "c.jpg"]
        for i, name in enumerate(photos):
            self.photo(name, step=i)
        lines = ["%s %s 1%d 20 %s %s" % (self.POSITIONS[header][i], height, i, photo, name)
                 for i, height, name in points for photo in photos]
        content = "\n".join([header] + lines) + "\n"
        gcp_path = os.path.join(self.project, "gcp_list.txt")
        with open(gcp_path, "w") as f:
            f.write(content)

        try:
            outputs, output = self.load(self.args(*options))
        finally:
            with open(gcp_path) as f:
                self.assertEqual(f.read(), content)

        exported = os.path.join(self.project, "exported.json")
        reconstruction = outputs["reconstruction"]
        reconstruction.gcp.export_opensfm_json(exported, reconstruction.photos)
        with open(exported) as f:
            for_opensfm = json.load(f)["points"]
        converted = [entry.extras for entry in reconstruction.gcp.iter_entries()]
        self.assertEqual(len(converted), len(photos) * len(for_opensfm))
        self.assertEqual(set(converted), {p["id"] for p in for_opensfm})
        return {p["id"]: p["position"].get("altitude") is not None for p in for_opensfm}, output

    def test_left_out_when_three_others_have_a_height(self):
        for header in self.POSITIONS:
            with self.subTest(header):
                points, output = self.job(header, [(0, "nan", "low"), (1, 100, "p1"), (2, 101, "p2"), (3, 102, "p3")])
                self.assertEqual(points, {"p1": True, "p2": True, "p3": True})
                self.assertIn("Control points without a height are left out: 1 (low). To use them, give their heights "
                              "or use --force-gps.", output)

    def test_job_stops_when_fewer_than_three_have_a_height(self):
        # Each point has three lines, so a count of lines would let the job go on.
        # The checkpoints have a height, but the model is not fitted to them.
        points = [(0, "nan", "low"), (1, 100, "p1"), (2, 101, "p2"), (3, 102, "CHK-1"), (4, 103, "CHK-2")]
        for header in self.POSITIONS:
            with self.subTest(header):
                with self.assertRaises(system.ExitException) as stop:
                    self.job(header, points)
                self.assertEqual(str(stop.exception),
                                 "Control points without a height in the GCP file: 1 (low). Control points with a "
                                 "height: 2, and the job needs at least 3. Give the missing heights, take the points "
                                 "without a height out of the file, or use --force-gps.")
                self.assertFalse(os.path.exists(os.path.join(self.project, "odm_georeferencing", "gcp_list_utm.txt")))

    def test_force_gps_keeps_them(self):
        for header in self.POSITIONS:
            for others in (1, 3):
                with self.subTest(header, others=others):
                    given = [(0, "nan", "low")] + [(i, 100, "p%d" % i) for i in range(1, others + 1)]
                    points, output = self.job(header, given, "--force-gps")
                    self.assertEqual(points, {name: height != "nan" for _, height, name in given})
                    self.assertNotIn("without a height", output)

    def test_checkpoint_without_a_height_stays(self):
        for header in self.POSITIONS:
            with self.subTest(header):
                points, output = self.job(header, [(0, "nan", "CHK-1"), (1, 100, "p1"), (2, 101, "p2")])
                self.assertEqual(points, {"CHK-1": False, "p1": True, "p2": True})
                self.assertNotIn("without a height", output)

    def test_log_names_the_first_points_and_the_number(self):
        points = [(i, "nan", "low%d" % i) for i in range(1, 7)] + [(7, 100, "p7"), (8, 100, "p8"), (9, 100, "p9")]
        _, output = self.job("EPSG:4326", [(0, "nan", "")] + points)
        self.assertIn("left out: 7 (9.0 45.0, low1, low2, low3, low4 and 2 more).", output)


if __name__ == '__main__':
    unittest.main()
