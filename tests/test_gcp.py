import tempfile
import time
import unittest
import os
import shutil

from modules.gcp import GCPFile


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

if __name__ == '__main__':
    unittest.main()