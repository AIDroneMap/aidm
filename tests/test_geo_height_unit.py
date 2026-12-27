"""
What the log says about the heights in a geo.txt whose coordinate system has
another unit than the meter. The photos are small images with invented metadata.
"""
import os
import re
import unittest

from test_gcp import HEIGHT_UNITS
from test_photos_without_position import PhotosTestCase

WARNING = re.compile(r"The coordinate system of the image geolocation file .*? as they are\.")


class TestGeoHeightUnit(PhotosTestCase):
    def load_with_geo_file(self, header, lines):
        """Run the dataset stage on three photos. Returns the photos and the warnings about the unit"""
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            self.photo(name)
        with open(os.path.join(self.project, "geo.txt"), "w") as f:
            f.write("\n".join([header] + lines) + "\n")

        outputs, log = self.load(self.args())
        return outputs["reconstruction"].photos, WARNING.findall(log)

    def test_every_kind_of_file(self):
        for name, (header, points, converted_points, unit) in HEIGHT_UNITS.items():
            with self.subTest(name):
                self.new_project()
                without_height = points[0].rsplit(" ", 1)[0]
                photos, warnings = self.load_with_geo_file(header, [
                    "a.jpg " + points[0], "b.jpg " + points[1], "c.jpg " + without_height, "other.jpg " + points[0]])

                for photo, converted in zip(photos, converted_points):
                    self.assertAlmostEqual(photo.altitude, float(converted.split()[2]), places=3)
                self.assertIsNone(photos[2].altitude)
                self.assertAlmostEqual(photos[2].latitude, 44.702, delta=0.002)
                self.assertAlmostEqual(photos[2].longitude, -85.612, delta=0.002)

                self.assertEqual(warnings, [] if unit is None else [
                    "The coordinate system of the image geolocation file uses the unit %s, but the heights in the file "
                    "are read as meters. Photos with a height: 2. Give the heights in meters, and leave the other "
                    "coordinates as they are." % unit])

    def test_no_warning_when_the_file_gives_no_height(self):
        _, warnings = self.load_with_geo_file("EPSG:2251", ["a.jpg 26607463.84 -26474.59"])
        self.assertEqual(warnings, [])

    def test_submodel_does_not_repeat_the_warning(self):
        self.project = os.path.join(self.tmp, "submodels", "submodel_0000")
        self.images = os.path.join(self.project, "images")
        os.makedirs(self.images)
        _, warnings = self.load_with_geo_file("EPSG:2251", ["a.jpg 26607463.84 -26474.59 330.5"])
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
