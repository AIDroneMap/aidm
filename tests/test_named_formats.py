"""The files and the area of a job are read as the format that the engine expects."""
import base64
import json
import os
import sys
import tempfile
import unittest
from io import BytesIO
from unittest import mock

import numpy as np
import rasterio
from PIL import Image
from rasterio.errors import RasterioIOError
from rasterio.transform import from_origin

from modules import context # first: it puts pdal on the import path
from modules import align
from modules import system
from modules.boundary import load_boundary
from modules.exiftool import extract_raw_thermal_image_data
from modules.osfm import OSFMContext

RING = [[10.0, 45.0], [10.001, 45.0], [10.001, 45.002], [10.0, 45.0]]


def geojson(crs=None, geometry_crs=None):
    polygon = {"type": "Polygon", "coordinates": [RING]}
    if geometry_crs is not None:
        polygon["crs"] = geometry_crs
    res = {"type": "FeatureCollection",
           "features": [{"type": "Feature", "properties": {}, "geometry": polygon}]}
    if crs is not None:
        res["crs"] = crs
    return res


class TestBoundary(unittest.TestCase):
    def test_geojson(self):
        named = {"type": "name", "properties": {"name": "urn:ogc:def:crs:OGC:1.3:CRS84"}}
        for area in [geojson(), geojson(named), json.dumps(geojson())]:
            with self.subTest(area=area):
                self.assertEqual([list(c) for c in load_boundary(area)], RING)
        # The named coordinate system counts
        utm = {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::32632"}}
        area = geojson(utm)
        area["features"][0]["geometry"]["coordinates"] = [[[500000, 0], [500001, 0], [500001, 1], [500000, 0]]]
        lon, lat = load_boundary(area, "+proj=longlat +datum=WGS84 +no_defs")[0]
        self.assertAlmostEqual(lon, 9)
        self.assertAlmostEqual(lat, 0)

    def test_other_vector_format(self):
        esri = {"geometryType": "esriGeometryPolygon", "spatialReference": {"wkid": 4326},
                "fields": [], "features": [{"attributes": {}, "geometry": {"rings": [RING]}}]}
        with self.assertRaises(Exception):
            load_boundary(esri)

    def test_linked_coordinate_system(self):
        properties = {"href": "crs.json", "type": "proj4"}
        link = {"type": "link", "properties": properties}
        upper = geojson()
        upper["CRS"] = {"Type": "URL", "properties": properties}
        for area in [geojson(link), json.dumps(geojson(link)), geojson(geometry_crs=link), upper]:
            with self.subTest(area=area):
                with self.assertRaisesRegex(IOError, "links to its coordinate system"):
                    load_boundary(area)


class TestRasters(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def test_align_raster(self):
        tiff = os.path.join(self.root, "align.tif")
        with rasterio.open(tiff, "w", driver="GTiff", width=8, height=8, count=1, dtype="float32",
                           crs="EPSG:32632", transform=from_origin(500000, 5000000, 1, 1)) as dst:
            dst.write(np.ones((1, 8, 8), dtype=np.float32))
        self.assertEqual(align.get_raster_crs(tiff), "EPSG:32632")
        with rasterio.open(align.reproject_raster(tiff, "EPSG:32633")) as src:
            self.assertEqual(src.crs.to_epsg(), 32633)

        png = os.path.join(self.root, "png.tif")
        Image.new("L", (8, 8)).save(png, format="PNG")
        with self.assertRaises(RasterioIOError):
            align.get_raster_crs(png)
        with self.assertRaises(system.SubprocessException):
            align.reproject_raster(png, "EPSG:32633")

    def test_align_raster_with_overviews_in_another_file(self):
        data = np.arange(64 * 64, dtype=np.float32).reshape(1, 64, 64)

        def write(name, value=None):
            path = os.path.join(self.root, name)
            with rasterio.open(path, "w", driver="GTiff", width=data.shape[2], height=data.shape[1], count=1,
                               dtype="float32", crs="EPSG:32632", transform=from_origin(500000, 5000000, 1, 1),
                               nodata=-1) as dst:
                dst.write(data if value is None else np.full_like(data, value))
            return path

        plain = write("plain.tif")
        self.assertEqual(align.without_overview_file(plain), plain)

        # The overviews hold other values than the raster, to see which one is read
        named = write("named.tif")
        overviews = write("other.tif", 9999)
        with rasterio.open(overviews, "r+") as dst:
            dst.build_overviews([2, 4])
        with rasterio.open(named, "r+") as dst:
            dst.update_tags(ns="OVERVIEWS", OVERVIEW_FILE=overviews)

        def smaller(path):
            with rasterio.open(path) as src:
                return src.read(1, out_shape=(32, 32))

        self.assertTrue((smaller(named) == 9999).all())
        copy = align.without_overview_file(named)
        np.testing.assert_array_equal(smaller(copy), smaller(plain))
        with rasterio.open(copy) as src:
            self.assertEqual((src.crs.to_epsg(), src.nodata, src.transform.c), (32632, -1, 500000))
            np.testing.assert_array_equal(src.read(), data)

    @unittest.skipIf(sys.platform == "win32", "the stand-in program is a POSIX script")
    def test_opensfm_reads_only_photo_formats(self):
        """OpenSfM asks GDAL for the size of a photo that Pillow cannot read"""
        photos = os.path.join(self.root, "photos")
        os.makedirs(photos)
        rgb = np.zeros((3, 32, 48), dtype=np.uint8)
        for driver in ["BMP", "GTiff", "JPEG", "PNG", "WEBP", "JP2OpenJPEG", "GIF", "PNM"]:
            bands = rgb[:1] if driver == "GIF" else rgb
            with rasterio.open(os.path.join(photos, driver), "w", driver=driver, width=48, height=32,
                               count=len(bands), dtype="uint8") as dst:
                dst.write(bands)
        with rasterio.open(os.path.join(photos, "float.tif"), "w", driver="GTiff", width=48, height=32,
                           count=3, dtype="float32") as dst:
            dst.write(rgb.astype(np.float32))
        with open(os.path.join(photos, "grid.jpg"), "w") as f:
            f.write("ncols 4\nnrows 2\nxllcorner 0\nyllcorner 0\ncellsize 1\n1 2 3 4\n5 6 7 8\n")

        os.makedirs(os.path.join(self.root, "bin"))
        program = os.path.join(self.root, "bin", "opensfm")
        with open(program, "w") as f:
            f.write("""#!%s
import json, os, sys
import rasterio
from opensfm.io import IoFilesystemDefault
folder, res = sys.argv[2], {}
for name in os.listdir(folder):
    path = os.path.join(folder, name)
    try:
        with rasterio.open(path) as src:
            driver = src.driver
        res[name] = [driver, list(IoFilesystemDefault.image_size(path))]
    except rasterio.errors.RasterioIOError:
        res[name] = None
with open(os.path.join(os.path.dirname(folder), "read.json"), "w") as f:
    json.dump(res, f)
""" % sys.executable)
        os.chmod(program, 0o755)

        with mock.patch.object(context, "opensfm_path", self.root):
            OSFMContext(photos).run("extract_metadata")
        with open(os.path.join(self.root, "read.json")) as f:
            read = json.load(f)

        self.assertIsNone(read.pop("grid.jpg"))
        self.assertEqual(read.pop("float.tif"), ["GTiff", [32, 48]])
        self.assertEqual(read, {name: [name, [32, 48]] for name in read})
        self.assertEqual(len(read), 8)

    @unittest.skipIf(sys.platform == "win32", "the stand-in program is a POSIX script")
    def test_raw_thermal_image(self):
        tags = {"Emissivity": 0.95, "ObjectDistance": "5 m", "AtmosphericTemperature": "20 C",
                "ReflectedApparentTemperature": "21 C", "IRWindowTemperature": "22 C",
                "IRWindowTransmission": 1, "RelativeHumidity": "50 %", "PlanckR1": 1, "PlanckB": 2,
                "PlanckF": 3, "PlanckO": 4, "PlanckR2": 5}
        exiftool = os.path.join(self.root, "exiftool")
        with open(exiftool, "w") as f:
            f.write('#!/bin/sh\ncat "%s/tags.json"\n' % self.root)
        os.chmod(exiftool, 0o755)

        def raw_image(fmt, dtype=np.uint16):
            buf = BytesIO()
            Image.fromarray(np.full((4, 6), 7, dtype=dtype)).save(buf, format=fmt)
            with open(os.path.join(self.root, "tags.json"), "w") as f:
                json.dump([dict(tags, RawThermalImage="base64:" + base64.b64encode(buf.getvalue()).decode())], f)
            return extract_raw_thermal_image_data("photo.jpg")

        with mock.patch.dict(os.environ, {"PATH": self.root + os.pathsep + os.environ["PATH"]}):
            for fmt, dtype in [("TIFF", np.uint16), ("PNG", np.uint16), ("JPEG", np.uint8)]:
                with self.subTest(format=fmt):
                    params, img = raw_image(fmt, dtype)
                    self.assertEqual(params["Emissivity"], 0.95)
                    self.assertEqual(img.shape, (4, 6, 1))
                    self.assertTrue((img == 7).all())
            self.assertEqual(raw_image("BMP", np.uint8), ({}, None))


if __name__ == "__main__":
    unittest.main()
