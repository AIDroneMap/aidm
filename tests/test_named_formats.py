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
from rasterio.control import GroundControlPoint
from rasterio.errors import RasterioIOError
from rasterio.rpc import RPC
from rasterio.transform import from_origin

from modules import context # first: it puts pdal on the import path
import pdal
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

        def smaller(path):
            with rasterio.open(path) as src:
                return src.read(1, out_shape=(32, 32))

        plain = write("plain.tif")
        plain_dir = os.path.join(self.root, "isolated_plain")
        os.mkdir(plain_dir)
        plain_copy = align.without_overview_file(plain, plain_dir)
        self.assertEqual(plain_copy, os.path.join(plain_dir, "align.tif"))
        self.assertEqual(os.listdir(plain_dir), ["align.tif"])

        # A sibling .ovr or .aux.xml file is not copied or read
        sibling_ovr = write("sibling.tif")
        with rasterio.open(sibling_ovr + ".ovr", "w", driver="GTiff", width=32, height=32, count=1,
                           dtype="float32") as dst:
            dst.write(np.full((1, 32, 32), 9999, dtype=np.float32))
        with open(sibling_ovr + ".aux.xml", "w", encoding="utf-8") as f:
            f.write("<PAMDataset><Metadata><MDI key=\"SIDE\">yes</MDI></Metadata></PAMDataset>")
        self.assertTrue((smaller(sibling_ovr) == 9999).all())
        sibling_dir = os.path.join(self.root, "isolated_sibling")
        os.mkdir(sibling_dir)
        sibling_copy = align.without_overview_file(sibling_ovr, sibling_dir)
        self.assertEqual(os.listdir(sibling_dir), ["align.tif"])
        np.testing.assert_array_equal(smaller(sibling_copy), smaller(plain))

        # The overviews hold other values than the raster, to see which one is read
        named = write("named.tif")
        overviews = write("other.tif", 9999)
        with rasterio.open(overviews, "r+") as dst:
            dst.build_overviews([2, 4])
        with rasterio.open(named, "r+") as dst:
            dst.update_tags(ns="OVERVIEWS", OVERVIEW_FILE=overviews)

        self.assertTrue((smaller(named) == 9999).all())
        named_dir = os.path.join(self.root, "isolated_named")
        os.mkdir(named_dir)
        copy = align.without_overview_file(named, named_dir)
        self.assertEqual(os.listdir(named_dir), ["align.tif"])
        np.testing.assert_array_equal(smaller(copy), smaller(plain))
        with rasterio.open(copy) as src:
            self.assertEqual((src.crs.to_epsg(), src.nodata, src.transform.c), (32632, -1, 500000))
            np.testing.assert_array_equal(src.read(), data)

    def _write_laz(self, path, srs="EPSG:32632"):
        pts = np.zeros(4, dtype=[("X", np.float64), ("Y", np.float64), ("Z", np.float64)])
        pts["X"] = [500000.0, 500010.0, 500000.0, 500010.0]
        pts["Y"] = [5000000.0, 5000000.0, 4999990.0, 4999990.0]
        pts["Z"] = [100.0, 101.0, 102.0, 103.0]
        pdal.Pipeline(json.dumps([{
            "type": "writers.las",
            "filename": path,
            "a_srs": srs,
            "scale_x": 0.01,
            "scale_y": 0.01,
            "scale_z": 0.01,
            "offset_x": 500000.0,
            "offset_y": 4999990.0,
            "offset_z": 0.0,
        }]), arrays=[pts]).execute()

    def _fake_codem(self, captured, fail=None):
        def preprocess(conf):
            captured["file"] = conf["FND_FILE"]
            captured["dir"] = os.path.dirname(conf["FND_FILE"])
            captured["entries"] = sorted(os.listdir(captured["dir"]))
            with rasterio.open(conf["FND_FILE"], "r", driver="GTiff") as src:
                captured["crs"] = src.crs.to_epsg() if src.crs is not None else None
                captured["transform"] = src.transform
                captured["area_or_point"] = src.tags().get("AREA_OR_POINT")
                captured["nodata"] = src.nodata
                captured["tags"] = src.tags(1)
                captured["data"] = src.read(1)
                captured["smaller"] = src.read(1, out_shape=(4, 4))
            if fail is not None:
                raise fail
            fnd = mock.Mock()
            aoi = mock.Mock()
            return fnd, aoi

        fake = mock.Mock()
        fake.CodemRunConfig = lambda fnd, aoi, OUTPUT_DIR: align.dataclasses.make_dataclass(
            "Cfg", [("FND_FILE", str), ("AOI_FILE", str), ("OUTPUT_DIR", str)]
        )(fnd, aoi, OUTPUT_DIR)
        fake.preprocess.side_effect = preprocess
        reg_result = mock.Mock(registration_parameters={"matrix": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]})
        fake.coarse_registration.return_value = reg_result
        fake.fine_registration.return_value = mock.Mock(
            registration_parameters={"matrix": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]},
            residual_vectors=[],
            residual_origins=[],
        )
        identity_matrix = " ".join(str(float(v)) for v in np.eye(4).ravel())
        fake.registration.ApplyRegistration.return_value.get_registration_transformation.return_value = mock.Mock(
            options={"matrix": identity_matrix}
        )
        return fake

    def test_compute_alignment_matrix_isolates_raster_and_cleans_up(self):
        laz = os.path.join(self.root, "input.laz")
        self._write_laz(laz, "EPSG:32632")
        stats = os.path.join(self.root, "stats")
        pixels = np.arange(64, dtype=np.float32).reshape(1, 8, 8)
        expected_transform = from_origin(500000, 5000000, 1, 1)

        def write_geo(name, crs="EPSG:32632", transform=expected_transform, nodata=None):
            path = os.path.join(self.root, name)
            kw = dict(driver="GTiff", width=8, height=8, count=1, dtype="float32")
            if crs is not None:
                kw["crs"] = crs
            if transform is not None:
                kw["transform"] = transform
            if nodata is not None:
                kw["nodata"] = nodata
            with rasterio.open(path, "w", **kw) as dst:
                dst.write(pixels)
            return path

        def write_sidecar_aux(path, srs=None, geotransform=None):
            parts = []
            if srs is not None:
                parts.append(f"<SRS>{srs}</SRS>")
            if geotransform is not None:
                parts.append(f"<GeoTransform>{geotransform}</GeoTransform>")
            parts.append(
                "<PAMRasterBand band=\"1\">"
                "<NoDataValue>42</NoDataValue>"
                "<Metadata>"
                "<MDI key=\"STATISTICS_MINIMUM\">-999</MDI>"
                "<MDI key=\"STATISTICS_MAXIMUM\">999</MDI>"
                "<MDI key=\"STATISTICS_MEAN\">500</MDI>"
                "<MDI key=\"STATISTICS_STDDEV\">123</MDI>"
                "</Metadata>"
                "</PAMRasterBand>"
            )
            with open(path + ".aux.xml", "w", encoding="utf-8") as f:
                f.write("<PAMDataset>" + "".join(parts) + "</PAMDataset>")

        def write_sidecar_ovr(path):
            with rasterio.open(path + ".ovr", "w", driver="GTiff", width=4, height=4, count=1,
                               dtype="float32") as dst:
                dst.write(np.full((1, 4, 4), 9999, dtype=np.float32))

        # Same CRS with sidecar .ovr and .aux.xml: pixels, overviews, nodata and stats stay ignored
        same = write_geo("same.tif", crs="EPSG:32632", nodata=-1)
        write_sidecar_aux(same)
        write_sidecar_ovr(same)
        captured = {}
        with mock.patch.object(align, "codem", self._fake_codem(captured)):
            matrix = align.compute_alignment_matrix(laz, same, stats)
        np.testing.assert_array_equal(matrix, np.eye(4))
        self.assertEqual(os.path.dirname(captured["dir"]), stats)
        self.assertEqual(captured["entries"], ["align.tif"])
        self.assertEqual(captured["nodata"], -1)
        self.assertFalse(any(k.startswith("STATISTICS_") for k in captured["tags"]))
        np.testing.assert_array_equal(captured["data"], pixels[0])
        self.assertFalse((captured["smaller"] == 9999).any())
        self.assertFalse(os.path.exists(captured["dir"]))

        # Different CRS: reprojected file is written into the same isolated dir, cleaned up after return
        reproj = write_geo("reproj.tif", crs="EPSG:32633")
        captured = {}
        with mock.patch.object(align, "codem", self._fake_codem(captured)):
            matrix = align.compute_alignment_matrix(laz, reproj, stats)
        np.testing.assert_array_equal(matrix, np.eye(4))
        self.assertEqual(os.path.dirname(captured["dir"]), stats)
        self.assertEqual(captured["entries"], ["align.tif", "align_reprojected_tmp.tif"])
        self.assertEqual(os.path.basename(captured["file"]), "align_reprojected_tmp.tif")
        self.assertFalse(os.path.exists(captured["dir"]))

        # Error from CODEM: temp dir cleanup owns both raster files (no direct os.unlink before rmtree)
        stats_err = os.path.join(self.root, "stats_err")
        captured = {}
        real_rmtree = align.shutil.rmtree
        real_unlink = align.os.unlink
        in_rmtree = [False]

        def tracked_rmtree(path, *args, **kwargs):
            in_rmtree[0] = True
            try:
                return real_rmtree(path, *args, **kwargs)
            finally:
                in_rmtree[0] = False

        def guard_unlink(path, *args, **kwargs):
            if not in_rmtree[0]:
                raise OSError("direct unlink of %s" % path)
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(align, "codem", self._fake_codem(captured, fail=RuntimeError("boom"))), \
                mock.patch.object(align.shutil, "rmtree", side_effect=tracked_rmtree), \
                mock.patch.object(align.os, "unlink", side_effect=guard_unlink):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                align.compute_alignment_matrix(laz, reproj, stats_err)
        self.assertFalse(os.path.exists(captured["dir"]))

        # Sidecar position (.tfw, .aux.xml, or both) is written onto the copy; other sidecar data is ignored
        tfw_only = write_geo("tfw_only.tif", crs="EPSG:32632", transform=None)
        with open(os.path.join(self.root, "tfw_only.tfw"), "w", encoding="utf-8") as f:
            f.write("1.0\n0.0\n0.0\n-1.0\n500000.5\n4999999.5\n")
        write_sidecar_aux(tfw_only)
        write_sidecar_ovr(tfw_only)

        aux_only = write_geo("aux_only.tif", crs=None, transform=None)
        write_sidecar_aux(aux_only, srs="EPSG:32632", geotransform="500000, 1, 0, 5000000, 0, -1")
        write_sidecar_ovr(aux_only)

        both = write_geo("both.tif", crs=None, transform=None)
        with open(os.path.join(self.root, "both.tfw"), "w", encoding="utf-8") as f:
            f.write("1.0\n0.0\n0.0\n-1.0\n500000.5\n4999999.5\n")
        write_sidecar_aux(both, srs="EPSG:32632")
        write_sidecar_ovr(both)

        for sidecar in (tfw_only, aux_only, both):
            with self.subTest(sidecar=os.path.basename(sidecar)):
                captured = {}
                with mock.patch.object(align, "codem", self._fake_codem(captured)):
                    matrix = align.compute_alignment_matrix(laz, sidecar, stats)
                np.testing.assert_array_equal(matrix, np.eye(4))
                self.assertEqual(captured["entries"], ["align.tif"])
                self.assertEqual(captured["crs"], 32632)
                self.assertEqual(captured["transform"], expected_transform)
                self.assertIsNone(captured["nodata"])
                self.assertFalse(any(k.startswith("STATISTICS_") for k in captured["tags"]))
                np.testing.assert_array_equal(captured["data"], pixels[0])
                self.assertFalse((captured["smaller"] == 9999).any())
                self.assertFalse(os.path.exists(captured["dir"]))

        # Conflicting sidecar position: copy matches what GDAL returns for the original
        shifted_transform = from_origin(500010, 5000020, 2, 2)

        aux_conflict = write_geo("aux_conflict.tif", crs=None, transform=expected_transform)
        write_sidecar_aux(aux_conflict, srs="EPSG:32632", geotransform="500010, 2, 0, 5000020, 0, -2")
        captured = {}
        with mock.patch.object(align, "codem", self._fake_codem(captured)):
            align.compute_alignment_matrix(laz, aux_conflict, stats)
        self.assertEqual(captured["entries"], ["align.tif"])
        self.assertEqual(captured["crs"], 32632)
        self.assertEqual(captured["transform"], shifted_transform)
        self.assertIsNone(captured["nodata"])
        self.assertFalse(any(k.startswith("STATISTICS_") for k in captured["tags"]))

        # Conflicting .aux.xml CRS and transform over embedded CRS and transform
        aux_override_both = write_geo("aux_override_both.tif", crs="EPSG:32633", transform=expected_transform)
        write_sidecar_aux(aux_override_both, srs="EPSG:32632", geotransform="500010, 2, 0, 5000020, 0, -2")
        captured = {}
        with mock.patch.object(align, "codem", self._fake_codem(captured)):
            align.compute_alignment_matrix(laz, aux_override_both, stats)
        self.assertEqual(captured["entries"], ["align.tif"])
        self.assertEqual(captured["crs"], 32632)
        self.assertEqual(captured["transform"], shifted_transform)

        # .tfw against an embedded transform: embedded transform wins, matching GDAL default order
        tfw_conflict = write_geo("tfw_conflict.tif", crs="EPSG:32632", transform=expected_transform)
        with open(os.path.join(self.root, "tfw_conflict.tfw"), "w", encoding="utf-8") as f:
            f.write("2.0\n0.0\n0.0\n-2.0\n500011.0\n5000019.0\n")
        captured = {}
        with mock.patch.object(align, "codem", self._fake_codem(captured)):
            align.compute_alignment_matrix(laz, tfw_conflict, stats)
        self.assertEqual(captured["entries"], ["align.tif"])
        self.assertEqual(captured["crs"], 32632)
        self.assertEqual(captured["transform"], expected_transform)

        # Pixel-is-point with conflicting .aux.xml transform preserves the original effective transform and pixel interpretation
        point_conflict = write_geo("point_conflict.tif", crs="EPSG:32632", transform=expected_transform)
        with rasterio.open(point_conflict, "r+", driver="GTiff") as dst:
            dst.update_tags(AREA_OR_POINT="Point")
        write_sidecar_aux(point_conflict, srs="EPSG:32632", geotransform="500010, 2, 0, 5000020, 0, -2")
        captured = {}
        with mock.patch.object(align, "codem", self._fake_codem(captured)):
            align.compute_alignment_matrix(laz, point_conflict, stats)
        self.assertEqual(captured["entries"], ["align.tif"])
        self.assertEqual(captured["crs"], 32632)
        self.assertEqual(captured["transform"], shifted_transform)
        self.assertEqual(captured["area_or_point"], "Area")

        # Pixel-is-area vs pixel-is-point in .aux.xml: copy keeps the original effective transform
        area_with_point_aux = write_geo("area_with_point_aux.tif", crs="EPSG:32632", transform=expected_transform)
        with rasterio.open(area_with_point_aux, "r+", driver="GTiff") as dst:
            dst.update_tags(AREA_OR_POINT="Area")
        with open(area_with_point_aux + ".aux.xml", "w", encoding="utf-8") as f:
            f.write("<PAMDataset><Metadata><MDI key=\"AREA_OR_POINT\">Point</MDI></Metadata></PAMDataset>")
        with rasterio.open(area_with_point_aux, "r", driver="GTiff") as orig:
            orig_transform = orig.transform
        captured = {}
        with mock.patch.object(align, "codem", self._fake_codem(captured)):
            align.compute_alignment_matrix(laz, area_with_point_aux, stats)
        self.assertEqual(captured["entries"], ["align.tif"])
        self.assertEqual(captured["transform"], orig_transform)

        # Raster with no position at all fails before copying and leaves no temp dir
        bare = write_geo("bare.tif", crs=None, transform=None)
        fake_codem = self._fake_codem({})
        with mock.patch.object(align, "codem", fake_codem):
            with self.assertRaisesRegex(ValueError, "no usable position"):
                align.compute_alignment_matrix(laz, bare, stats)
        fake_codem.preprocess.assert_not_called()
        self.assertEqual([n for n in os.listdir(stats) if n.startswith("aidm-align-")], [])

        # GCPs inside the file and in .aux.xml survive onto the isolated copy and go through gdalwarp
        gcps = [
            GroundControlPoint(row=0, col=0, x=500000.0, y=5000000.0, z=0.0, id="1"),
            GroundControlPoint(row=0, col=8, x=500008.0, y=5000000.0, z=0.0, id="2"),
            GroundControlPoint(row=8, col=0, x=500000.0, y=4999992.0, z=0.0, id="3"),
            GroundControlPoint(row=8, col=8, x=500008.0, y=4999992.0, z=0.0, id="4"),
        ]
        gcp_inside = os.path.join(self.root, "gcp_inside.tif")
        with rasterio.open(gcp_inside, "w", driver="GTiff", width=8, height=8, count=1, dtype="float32",
                           gcps=gcps, crs="EPSG:32632") as dst:
            dst.write(pixels)

        gcp_aux = write_geo("gcp_aux.tif", crs=None, transform=None)
        gcp_items = "".join(
            f'<GCP Id="{g.id}" Pixel="{g.col}" Line="{g.row}" X="{g.x}" Y="{g.y}" Z="{g.z}"/>'
            for g in gcps
        )
        with open(gcp_aux + ".aux.xml", "w", encoding="utf-8") as f:
            f.write(f'<PAMDataset><GCPList Projection="EPSG:32632">{gcp_items}</GCPList></PAMDataset>')

        for gcp_raster in (gcp_inside, gcp_aux):
            with self.subTest(gcp_raster=os.path.basename(gcp_raster)):
                captured = {}
                real_run = system.run

                def spy_run(cmd, *args, **kwargs):
                    src_path = cmd[3]
                    captured["src_entries"] = sorted(os.listdir(os.path.dirname(src_path)))
                    with rasterio.open(src_path, "r", driver="GTiff") as src:
                        captured["src_gcps"] = len(src.gcps[0])
                        captured["src_gcp_crs"] = src.gcps[1].to_epsg() if src.gcps[1] else None
                    return real_run(cmd, *args, **kwargs)

                with mock.patch.object(align, "codem", self._fake_codem(captured)), \
                        mock.patch.object(system, "run", side_effect=spy_run):
                    matrix = align.compute_alignment_matrix(laz, gcp_raster, stats)
                np.testing.assert_array_equal(matrix, np.eye(4))
                self.assertEqual(captured["src_entries"], ["align.tif"])
                self.assertEqual(captured["src_gcps"], 4)
                self.assertEqual(captured["src_gcp_crs"], 32632)
                self.assertEqual(captured["crs"], 32632)
                self.assertFalse(captured["transform"].is_identity)
                self.assertEqual(os.path.basename(captured["file"]), "align_reprojected_tmp.tif")
                self.assertFalse(os.path.exists(captured["dir"]))

        # RPCs inside the file and in .aux.xml survive onto the isolated copy when reprojecting
        rpc_obj = RPC(
            height_off=100.0, height_scale=50.0,
            lat_off=45.15, lat_scale=0.001,
            long_off=9.0, long_scale=0.001,
            line_off=4.0, line_scale=4.0,
            samp_off=4.0, samp_scale=4.0,
            line_num_coeff=[0.0, 0.0, -1.0] + [0.0] * 17,
            line_den_coeff=[1.0] + [0.0] * 19,
            samp_num_coeff=[0.0, 1.0] + [0.0] * 18,
            samp_den_coeff=[1.0] + [0.0] * 19,
        )
        rpc_inside = write_geo("rpc_inside.tif", crs=None, transform=None)
        with rasterio.open(rpc_inside, "r+", driver="GTiff") as dst:
            dst.rpcs = rpc_obj

        rpc_aux = write_geo("rpc_aux.tif", crs=None, transform=None)
        def fmt_coeffs(vals):
            return " ".join(str(v) for v in vals)
        with open(rpc_aux + ".aux.xml", "w", encoding="utf-8") as f:
            f.write(
                '<PAMDataset><Metadata domain="RPC">'
                f'<MDI key="HEIGHT_OFF">{rpc_obj.height_off}</MDI><MDI key="HEIGHT_SCALE">{rpc_obj.height_scale}</MDI>'
                f'<MDI key="LAT_OFF">{rpc_obj.lat_off}</MDI><MDI key="LAT_SCALE">{rpc_obj.lat_scale}</MDI>'
                f'<MDI key="LONG_OFF">{rpc_obj.long_off}</MDI><MDI key="LONG_SCALE">{rpc_obj.long_scale}</MDI>'
                f'<MDI key="LINE_OFF">{rpc_obj.line_off}</MDI><MDI key="LINE_SCALE">{rpc_obj.line_scale}</MDI>'
                f'<MDI key="SAMP_OFF">{rpc_obj.samp_off}</MDI><MDI key="SAMP_SCALE">{rpc_obj.samp_scale}</MDI>'
                f'<MDI key="LINE_NUM_COEFF">{fmt_coeffs(rpc_obj.line_num_coeff)}</MDI>'
                f'<MDI key="LINE_DEN_COEFF">{fmt_coeffs(rpc_obj.line_den_coeff)}</MDI>'
                f'<MDI key="SAMP_NUM_COEFF">{fmt_coeffs(rpc_obj.samp_num_coeff)}</MDI>'
                f'<MDI key="SAMP_DEN_COEFF">{fmt_coeffs(rpc_obj.samp_den_coeff)}</MDI>'
                '</Metadata></PAMDataset>'
            )

        for rpc_raster in (rpc_inside, rpc_aux):
            with self.subTest(rpc_raster=os.path.basename(rpc_raster)):
                captured = {}
                real_run = system.run

                def spy_run(cmd, *args, **kwargs):
                    src_path = cmd[3]
                    captured["src_entries"] = sorted(os.listdir(os.path.dirname(src_path)))
                    with rasterio.open(src_path, "r", driver="GTiff") as src:
                        captured["src_rpcs"] = src.rpcs
                    return real_run(cmd, *args, **kwargs)

                with mock.patch.object(align, "codem", self._fake_codem(captured)), \
                        mock.patch.object(system, "run", side_effect=spy_run):
                    matrix = align.compute_alignment_matrix(laz, rpc_raster, stats)
                np.testing.assert_array_equal(matrix, np.eye(4))
                self.assertEqual(captured["src_entries"], ["align.tif"])
                self.assertIsNotNone(captured["src_rpcs"])
                self.assertEqual(captured["src_rpcs"].lat_off, rpc_obj.lat_off)
                self.assertEqual(captured["src_rpcs"].long_off, rpc_obj.long_off)
                self.assertEqual(captured["crs"], 32632)
                self.assertFalse(captured["transform"].is_identity)
                self.assertEqual(os.path.basename(captured["file"]), "align_reprojected_tmp.tif")
                self.assertFalse(os.path.exists(captured["dir"]))

        # RPCs with the same CRS as the point cloud have no transform to pass to CODEM
        rpc_same = write_geo("rpc_same.tif", crs="EPSG:32632", transform=None)
        with rasterio.open(rpc_same, "r+", driver="GTiff") as dst:
            dst.rpcs = rpc_obj
        fake_codem = self._fake_codem({})
        with mock.patch.object(align, "codem", fake_codem):
            with self.assertRaisesRegex(ValueError, "no usable position"):
                align.compute_alignment_matrix(laz, rpc_same, stats)
        fake_codem.preprocess.assert_not_called()

        # Reprojected point cloud keeps per-file cleanup
        laz_other = os.path.join(self.root, "align_32633.laz")
        self._write_laz(laz_other, "EPSG:32633")
        reproj_laz = os.path.join(self.root, "align_32633_reprojected_tmp.laz")
        with mock.patch.object(align, "codem", self._fake_codem({})) as fake_pc_codem:
            fake_pc_codem.preprocess.side_effect = RuntimeError("pc boom")
            with self.assertRaisesRegex(RuntimeError, "pc boom"):
                align.compute_alignment_matrix(laz, laz_other, stats)
        self.assertFalse(os.path.exists(reproj_laz))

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
