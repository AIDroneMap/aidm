"""
What a job does with the accuracies and the angles in a geo.txt when a line
gives only some of them. The photos are small images with invented metadata.
"""
import json
import os
import re
import unittest

from test_photos_without_position import PhotosTestCase

NOT_USED = re.compile(r"\[WARNING\] (.*in the image geolocation file.*?)(?:\x1b|$)", re.MULTILINE)

ANGLES = ("Yaw, pitch and roll of %s photos in the image geolocation file are not used, because one or two of the three "
          "are nan. These photos keep the angles of their own metadata, if they have any.")
HORIZONTAL = ("%s photos have a vertical accuracy in the image geolocation file, but no horizontal one. For the "
              "horizontal one the photo's own metadata counts, or 3 m without it.")
VERTICAL = ("%s photos have a horizontal accuracy in the image geolocation file, but no vertical one. For the vertical "
            "one the photo's own metadata counts, or 9 m without it.")
ACCURACIES = ("The accuracies of %s photos in the image geolocation file are not used as given, because one of the two "
              "is not a number above 0. After a horizontal one above 0, a negative vertical one counts as the same "
              "number. The other photos get 3 m horizontal and 9 m vertical.")

# The metadata of a photo with accuracies of its own. The engine doubles them
OWN = {"Camera_GPSXYAccuracy": 0.1, "Camera_GPSZAccuracy": 0.3}
OWN_XY, OWN_Z = 0.2, 0.6


def refuse_constant(name):
    raise ValueError("%s is not valid JSON" % name)


class TestGeoAccuracy(PhotosTestCase):
    def load_with_geo_file(self, lines, *options, **tags):
        """
        Run the dataset stage on three photos
        :return the photos, the horizontal and the vertical accuracy that OpenSfM gets for each, and the warnings
        """
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            self.photo(name, **tags)
        with open(os.path.join(self.project, "geo.txt"), "w") as f:
            f.write("\n".join(["EPSG:4326"] + lines) + "\n")

        args = self.args(*options)
        outputs, log = self.load(args)
        json.loads(self.read("images.json"), parse_constant=refuse_constant)
        photos = outputs["reconstruction"].photos
        gps = [p.to_opensfm_exif(gps_accuracy=args.gps_accuracy)["gps"] for p in photos]
        return photos, [(g["latitude_std"], g["altitude_std"]) for g in gps], NOT_USED.findall(log)

    def check(self, columns, without_own, with_own, warning):
        """The accuracies for a line with these columns after the angles, for a photo without and with its own"""
        for tags, expected in (({}, without_own), (OWN, with_own)):
            with self.subTest(columns=columns, tags=tags):
                self.new_project()
                photos, accuracies, warnings = self.load_with_geo_file(["a.jpg 9 45 160 10 5 3 " + columns], **tags)
                self.assertEqual(accuracies[0], expected)
                self.assertEqual((photos[0].yaw, photos[0].pitch, photos[0].roll), (10, 5, 3))
                self.assertEqual(warnings, [] if warning is None else [warning % 1])

    def test_both_accuracies(self):
        for columns in ("0.02 0.04", "0.02 0.04 text"):
            self.check(columns, (0.02, 0.04), (0.02, 0.04), None)

    def test_no_accuracy(self):
        for columns in ("", "nan nan", "text", "some text", "text 0.04"):
            self.check(columns, (3, 9), (3, 9), None)

    def test_missing_vertical_accuracy(self):
        for columns in ("0.02", "0.02 nan", "0.02 nan text", "0.02 inf", "0.02 text"):
            self.check(columns, (0.02, 9), (0.02, OWN_Z), VERTICAL)

    def test_missing_horizontal_accuracy(self):
        for columns in ("nan 0.04", "inf 0.04"):
            self.check(columns, (3, 0.04), (OWN_XY, 0.04), HORIZONTAL)

    def test_unusable_number(self):
        self.check("0.02 -1", (0.02, 0.02), (0.02, 0.02), ACCURACIES)
        for columns in ("0 0.04", "0.02 0", "-1 -1", "0", "0 nan", "nan -1", "inf inf"):
            self.check(columns, (3, 9), (3, 9), ACCURACIES)

    def test_own_accuracy_that_is_no_accuracy(self):
        for own in (0, -1, "nan"):
            with self.subTest(own=own):
                self.new_project()
                _, accuracies, _ = self.load_with_geo_file(
                    ["a.jpg 9 45 160 10 5 3 0.02 nan", "b.jpg 9 45 160 10 5 3 nan 0.04", "c.jpg 9 45 160"],
                    Camera_GPSXYAccuracy=own, Camera_GPSZAccuracy=own)
                self.assertEqual(accuracies, [(0.02, 9), (3, 0.04), (3, 9)])

    def test_angles(self):
        for angles, warnings in (("nan 5 3", [ANGLES % 1]), ("10 nan nan", [ANGLES % 1]), ("nan nan nan", [])):
            with self.subTest(angles=angles):
                self.new_project()
                photos, accuracies, given = self.load_with_geo_file(["a.jpg 9 45 160 %s 0.02 0.04" % angles])
                self.assertEqual((photos[0].yaw, photos[0].pitch, photos[0].roll), (90, 0, 0))
                self.assertEqual(accuracies[0], (0.02, 0.04))
                self.assertEqual(given, warnings)

    LINES = ["a.jpg 9 45 160 nan 5 3 0.02 nan", "b.jpg 9 45 160 nan 5 3 0.02", "c.jpg 9 45 160 10 5 3 nan 0.04",
             "other.jpg 9 45 160 nan 5 3 0.02 nan"]

    def test_one_warning_for_each_kind(self):
        _, _, warnings = self.load_with_geo_file(self.LINES)
        self.assertEqual(warnings, [ANGLES % 2, HORIZONTAL % 1, VERTICAL % 2])

    def test_option_that_sets_every_accuracy(self):
        _, accuracies, warnings = self.load_with_geo_file(self.LINES, "--gps-accuracy", "5")
        self.assertEqual(accuracies, [(5, 5)] * 3)
        self.assertEqual(warnings, [ANGLES % 2])

    def test_submodel_does_not_repeat_the_warnings(self):
        self.project = os.path.join(self.tmp, "submodels", "submodel_0000")
        self.images = os.path.join(self.project, "images")
        os.makedirs(self.images)
        _, accuracies, warnings = self.load_with_geo_file(self.LINES)
        self.assertEqual(accuracies, [(0.02, 9), (0.02, 9), (3, 0.04)])
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
