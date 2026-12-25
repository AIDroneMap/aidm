import os
import shutil
import tempfile
import unittest

from osgeo import ogr

from modules import system
from modules.cropper import Cropper


def write_las(csv_path, las_path, origin_x, origin_y, size=30):
    with open(csv_path, "w", encoding="utf-8") as f:
        f.write("X,Y,Z\n")
        for dx in range(size + 1):
            for dy in range(size + 1 - dx):
                f.write("%.2f,%.2f,10.00\n" % (origin_x + dx, origin_y + dy))

    system.run([
        "pdal", "translate",
        "-i", csv_path,
        "-o", las_path,
        "--writers.las.a_srs=EPSG:32632",
        "--writers.las.offset_x=%s" % origin_x,
        "--writers.las.offset_y=%s" % origin_y,
        "--writers.las.offset_z=0",
        "--writers.las.scale_x=0.01",
        "--writers.las.scale_y=0.01",
        "--writers.las.scale_z=0.01",
    ])


def read_polygon(gpkg_path):
    ds = ogr.GetDriverByName("GPKG").Open(gpkg_path, 0)
    if ds is None:
        raise AssertionError("Could not open %s" % gpkg_path)
    try:
        layer = ds.GetLayer()
        features = list(layer)
        if len(features) != 1:
            raise AssertionError("Expected 1 feature in %s, got %d" % (gpkg_path, len(features)))
        return features[0].GetGeometryRef().Clone()
    finally:
        ds = None


class TestCropperFolderNames(unittest.TestCase):
    def test_bounds_match_with_apostrophe_and_brackets(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        plain_dir = os.path.join(tmp.name, "plain")
        apostrophe_dir = os.path.join(tmp.name, "Vigna d'oro")
        bracket_dir = os.path.join(tmp.name, "Vigna [2]")
        neighbour_dir = os.path.join(tmp.name, "Vigna 2")
        for folder in (plain_dir, apostrophe_dir, bracket_dir, neighbour_dir):
            os.makedirs(folder)

        plain_cloud = os.path.join(plain_dir, "odm_georeferenced_model.las")
        write_las(os.path.join(tmp.name, "plain.csv"), plain_cloud, 500000, 5000000)

        # Put a shifted decimated cloud in Vigna 2 so an unescaped glob picks it up.
        neighbour_decimated = os.path.join(neighbour_dir, "odm_georeferenced_model.decimated.las")
        write_las(os.path.join(tmp.name, "neighbour.csv"), neighbour_decimated, 500200, 5000200)

        plain_gpkg = Cropper(plain_dir, "odm_georeferenced_model").create_bounds_gpkg(
            plain_cloud, buffer_distance=0, decimation_step=1
        )
        plain_geom = read_polygon(plain_gpkg)
        self.assertGreater(plain_geom.Area(), 0.0)

        for name, folder in (("Vigna d'oro", apostrophe_dir), ("Vigna [2]", bracket_dir)):
            with self.subTest(folder=name):
                cloud = os.path.join(folder, "odm_georeferenced_model.las")
                shutil.copy2(plain_cloud, cloud)
                gpkg = Cropper(folder, "odm_georeferenced_model").create_bounds_gpkg(
                    cloud, buffer_distance=0, decimation_step=1
                )
                geom = read_polygon(gpkg)
                self.assertGreater(geom.Area(), 0.0)
                self.assertAlmostEqual(plain_geom.SymmetricDifference(geom).Area(), 0.0, places=6)

        self.assertTrue(os.path.isfile(neighbour_decimated))


if __name__ == "__main__":
    unittest.main()
