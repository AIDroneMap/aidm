import hashlib
import os
import shutil
import tempfile
import tracemalloc
import unittest
from unittest import mock

import fiona
import numpy as np
import rasterio
from edt import edt
from rasterio.enums import ColorInterp
from rasterio.mask import mask
from rasterio.transform import Affine

from modules import orthophoto

CRS = "EPSG:32617"
ORIGIN_X, ORIGIN_Y, PIXEL = 500000.0, 4000000.0, 0.5
TRANSFORM = Affine(PIXEL, 0, ORIGIN_X, 0, -PIXEL, ORIGIN_Y)
BLOCK = 64
MIB = 1024 * 1024


# The 0.1.0 code, kept as the reference: it works on the whole raster at once.
def full_array_mask_raster(input_raster, vector_mask, output_raster, blend_distance=20, only_max_coords_feature=False):
    with rasterio.open(input_raster, 'r') as rast:
        with fiona.open(vector_mask) as src:
            burn_features = src

            if only_max_coords_feature:
                max_coords_count = 0
                max_coords_feature = None
                for feature in src:
                    if feature is not None:
                        # No complex shapes
                        if len(feature['geometry']['coordinates'][0]) > max_coords_count:
                            max_coords_count = len(feature['geometry']['coordinates'][0])
                            max_coords_feature = feature
                if max_coords_feature is not None:
                    burn_features = [max_coords_feature]

            shapes = [feature["geometry"] for feature in burn_features]
            out_image, out_transform = mask(rast, shapes, nodata=0)

            if blend_distance > 0:
                if out_image.shape[0] >= 4:
                    alpha_band = out_image[-1]
                    dist_t = edt(alpha_band, black_border=True, parallel=0)
                    dist_t[dist_t <= blend_distance] /= blend_distance
                    dist_t[dist_t > blend_distance] = 1
                    np.multiply(alpha_band, dist_t, out=alpha_band, casting="unsafe")

            with rasterio.open(output_raster, 'w', BIGTIFF="IF_SAFER", **rast.profile) as dst:
                dst.colorinterp = rast.colorinterp
                dst.write(out_image)

            return output_raster


# The 0.1.0 code, kept as the reference: it works on the whole raster at once.
def full_array_feather_raster(input_raster, output_raster, blend_distance=20):
    with rasterio.open(input_raster, 'r') as rast:
        out_image = rast.read()
        if blend_distance > 0:
            if out_image.shape[0] >= 4:
                alpha_band = out_image[-1]
                dist_t = edt(alpha_band, black_border=True, parallel=0)
                dist_t[dist_t <= blend_distance] /= blend_distance
                dist_t[dist_t > blend_distance] = 1
                np.multiply(alpha_band, dist_t, out=alpha_band, casting="unsafe")

        with rasterio.open(output_raster, 'w', BIGTIFF="IF_SAFER", **rast.profile) as dst:
            dst.colorinterp = rast.colorinterp
            dst.write(out_image)

        return output_raster


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def write_raster(path, data, tiled=True, compress="LZW"):
    """Write a RGBA uint8 GeoTIFF with a projected CRS."""
    count, height, width = data.shape
    options = dict(driver="GTiff", width=width, height=height, count=count, dtype="uint8",
                   crs=CRS, transform=TRANSFORM, compress=compress, photometric="RGB")
    if tiled:
        options.update(tiled=True, blockxsize=BLOCK, blockysize=BLOCK)
    with rasterio.open(path, "w", **options) as dst:
        dst.write(data)
        dst.colorinterp = [ColorInterp.red, ColorInterp.green, ColorInterp.blue, ColorInterp.alpha][:count]


def synthetic_rgba(width=700, height=520, seed=1):
    """
    Noise in RGB. The alpha band has an irregular opaque region that touches the
    left and bottom borders, is transparent at the top and right borders, and has
    holes, a one pixel hole and a patch of alpha 128.
    """
    rng = np.random.default_rng(seed)
    data = rng.integers(0, 256, size=(4, height, width), dtype=np.uint8)

    yy, xx = np.mgrid[0:height, 0:width]
    alpha = np.zeros((height, width), dtype=np.uint8)
    alpha[((xx - 350) / 320.) ** 2 + ((yy - 260) / 230.) ** 2 < 1] = 255
    alpha[100:300, 0:40] = 255          # opaque, touches the left border
    alpha[height - 20:, 200:420] = 255  # opaque, touches the bottom border
    alpha[:30, 600:] = 0                # transparent, touches the top and right borders

    alpha[124:132, 120:136] = 0         # hole across a window corner
    alpha[190:200, 63:66] = 0           # hole across a block edge
    alpha[300:320, 300:320] = 0         # hole far from window edges
    alpha[(yy - 400) ** 2 + (xx - 500) ** 2 < 12 ** 2] = 0
    alpha[256, 256] = 0                 # single pixel hole
    alpha[200:260, 400:470] = 128       # other non-zero alpha value
    data[3] = alpha
    return data


def pixel_to_world(points):
    return [(ORIGIN_X + col * PIXEL, ORIGIN_Y - row * PIXEL) for col, row in points]


def write_cutline(path, big, small):
    """Two polygons given as lists of (col, row) points. big has more points."""
    schema = {"geometry": "Polygon", "properties": {"id": "int"}}
    with fiona.open(path, "w", driver="GPKG", schema=schema, crs=CRS) as dst:
        for i, points in enumerate((big, small)):
            ring = pixel_to_world(points + points[:1])
            dst.write({"geometry": {"type": "Polygon", "coordinates": [ring]}, "properties": {"id": i}})


# Crosses the raster: it starts outside on the left, cuts the top and right.
BIG_CUTLINE = [(-50, 80), (300, -30), (400, 40), (720, 150), (650, 500), (400, 600), (100, 430), (-30, 300)]
# A triangle in the top right corner, outside the big polygon.
SMALL_CUTLINE = [(600, -10), (710, -10), (710, 60)]
# Far from the raster
OUTSIDE_CUTLINE = [(2000, 2000), (2100, 2000), (2100, 2100), (2000, 2100)]


class OrthophotoTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aidm_test_ortho_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def set_window_pixels(self, value):
        patcher = mock.patch.object(orthophoto, "WINDOW_PIXELS", value, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def path(self, name):
        return os.path.join(self.tmp, name)

    def assert_same_raster(self, actual, expected):
        with rasterio.open(actual) as a, rasterio.open(expected) as e:
            self.assertEqual(a.profile, e.profile)
            self.assertEqual(a.colorinterp, e.colorinterp)
            self.assertEqual(a.crs, e.crs)
            self.assertEqual(a.transform, e.transform)
            self.assertEqual(a.count, e.count)
            for band in range(1, e.count + 1):
                np.testing.assert_array_equal(a.read(band), e.read(band), err_msg="band %d" % band)
        self.assertEqual(sha256(actual), sha256(expected))


class TestWindowedRasters(OrthophotoTestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = tempfile.mkdtemp(prefix="aidm_test_ortho_in_")
        data = synthetic_rgba()
        cls.tiled = os.path.join(cls.shared, "tiled.tif")
        cls.striped = os.path.join(cls.shared, "striped.tif")
        cls.deflate = os.path.join(cls.shared, "deflate.tif")
        write_raster(cls.tiled, data, tiled=True, compress="LZW")
        write_raster(cls.striped, data, tiled=False, compress="LZW")
        write_raster(cls.deflate, data, tiled=True, compress="DEFLATE")
        cls.cutline = os.path.join(cls.shared, "cutline.gpkg")
        write_cutline(cls.cutline, BIG_CUTLINE, SMALL_CUTLINE)
        cls.outside = os.path.join(cls.shared, "outside.gpkg")
        write_cutline(cls.outside, OUTSIDE_CUTLINE, OUTSIDE_CUTLINE[:3])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.shared, ignore_errors=True)

    def setUp(self):
        super().setUp()
        # Windows of one block row and two blocks wide: many windows, with
        # partial ones at the right and bottom edges (700 and 520 px)
        self.set_window_pixels(BLOCK * 2 * BLOCK)

    def check_mask(self, source, cutline, blend_distance, only_max):
        actual = self.path("mask_new.tif")
        expected = self.path("mask_ref.tif")
        result = orthophoto.compute_mask_raster(source, cutline, actual, blend_distance=blend_distance,
                                                only_max_coords_feature=only_max)
        self.assertEqual(result, actual)
        full_array_mask_raster(source, cutline, expected, blend_distance=blend_distance,
                               only_max_coords_feature=only_max)
        self.assert_same_raster(actual, expected)
        os.remove(actual)
        os.remove(expected)

    def check_feather(self, source, blend_distance):
        actual = self.path("feather_new.tif")
        expected = self.path("feather_ref.tif")
        result = orthophoto.feather_raster(source, actual, blend_distance=blend_distance)
        self.assertEqual(result, actual)
        full_array_feather_raster(source, expected, blend_distance=blend_distance)
        self.assert_same_raster(actual, expected)
        os.remove(actual)
        os.remove(expected)

    def test_input_is_split_in_many_windows(self):
        """The test input really goes through many windows, some of them partial."""
        with rasterio.open(self.tiled) as rast:
            windows = list(orthophoto.processing_windows(rast))
            self.assertEqual(rast.block_shapes[0], (BLOCK, BLOCK))
        self.assertGreater(len(windows), 50)
        self.assertEqual(sum(w.width * w.height for w in windows), 700 * 520)
        self.assertTrue(any(w.width < 128 for w in windows))
        self.assertTrue(any(w.height < BLOCK for w in windows))

    def test_mask_raster_same_as_full_array(self):
        """compute_mask_raster gives the same file as the full array code."""
        for only_max in (True, False):
            for blend in (20, 90):
                with self.subTest(only_max_coords_feature=only_max, blend_distance=blend):
                    self.check_mask(self.tiled, self.cutline, blend, only_max)

    def test_mask_raster_only_max_coords_feature_matters(self):
        """The two cutline features give different masks, so the option is tested."""
        one = self.path("one.tif")
        both = self.path("both.tif")
        orthophoto.compute_mask_raster(self.tiled, self.cutline, one, only_max_coords_feature=True)
        orthophoto.compute_mask_raster(self.tiled, self.cutline, both, only_max_coords_feature=False)
        self.assertNotEqual(sha256(one), sha256(both))

    def test_mask_raster_without_blend(self):
        """blend_distance 0 only applies the cutline."""
        self.check_mask(self.tiled, self.cutline, 0, True)

    def test_mask_raster_deflate(self):
        """Same bytes with DEFLATE compression."""
        self.check_mask(self.deflate, self.cutline, 20, True)

    def test_mask_raster_striped_input(self):
        """Same file for an untiled (striped) input."""
        for blend in (20, 90):
            with self.subTest(blend_distance=blend):
                self.check_mask(self.striped, self.cutline, blend, False)

    def test_mask_raster_cutline_outside_the_raster(self):
        """A cutline that misses the raster gives an all transparent raster, like the full array code."""
        actual = self.path("outside_new.tif")
        expected = self.path("outside_ref.tif")
        orthophoto.compute_mask_raster(self.tiled, self.outside, actual)
        full_array_mask_raster(self.tiled, self.outside, expected)
        self.assert_same_raster(actual, expected)
        with rasterio.open(actual) as rast:
            self.assertEqual(int(rast.read().max()), 0)

    def test_blend_changes_the_alpha_band(self):
        """The input is not trivial: feathering and the cutline both change the alpha band."""
        out = self.path("mask.tif")
        orthophoto.compute_mask_raster(self.tiled, self.cutline, out, blend_distance=20, only_max_coords_feature=True)
        with rasterio.open(self.tiled) as src, rasterio.open(out) as dst:
            before = src.read(4)
            after = dst.read(4)
        self.assertGreater(len(set(np.unique(after)) - {0, 128, 255}), 10)
        self.assertGreater(int(np.count_nonzero((before > 0) & (after == 0))), 1000)
        self.assertGreater(int(np.count_nonzero(before == 0)), 1000)

    def test_mask_raster_leaves_no_temporary_file(self):
        """The helper raster for the cutline is removed."""
        orthophoto.compute_mask_raster(self.tiled, self.cutline, self.path("mask.tif"))
        self.assertEqual(os.listdir(self.tmp), ["mask.tif"])

    def test_feather_raster_same_as_full_array(self):
        """feather_raster gives the same file as the full array code."""
        for blend in (20, 90):
            with self.subTest(blend_distance=blend):
                self.check_feather(self.tiled, blend)

    def test_feather_raster_without_blend(self):
        """blend_distance 0 copies the raster."""
        self.check_feather(self.tiled, 0)

    def test_feather_raster_deflate(self):
        """Same bytes with DEFLATE compression."""
        self.check_feather(self.deflate, 20)

    def test_feather_raster_striped_input(self):
        """Same file for an untiled (striped) input."""
        for blend in (20, 90):
            with self.subTest(blend_distance=blend):
                self.check_feather(self.striped, blend)


class TestMemory(OrthophotoTestCase):
    SIZE = 2048
    BANDS = 4
    ONE_BAND = SIZE * SIZE

    def setUp(self):
        super().setUp()
        rng = np.random.default_rng(2)
        data = rng.integers(0, 256, size=(self.BANDS, self.SIZE, self.SIZE), dtype=np.uint8)
        data[3] = 255
        data[3, 700:800, 900:1200] = 0
        data[3, :, :50] = 0
        self.source = self.path("big.tif")
        with rasterio.open(self.source, "w", driver="GTiff", width=self.SIZE, height=self.SIZE, count=self.BANDS,
                           dtype="uint8", crs=CRS, transform=TRANSFORM, compress="DEFLATE", tiled=True,
                           blockxsize=256, blockysize=256, photometric="RGB") as dst:
            dst.write(data)
            dst.colorinterp = [ColorInterp.red, ColorInterp.green, ColorInterp.blue, ColorInterp.alpha]
        del data

        side = self.SIZE
        self.cutline = self.path("cutline.gpkg")
        write_cutline(self.cutline,
                      [(-10, 100), (side // 2, -10), (side + 10, 200), (side + 10, side - 100), (side // 2, side + 10), (-10, side - 300)],
                      [(0, 0), (10, 0), (10, 10)])
        self.set_window_pixels(256 * 256)

    def peak(self, func, *args, **kwargs):
        tracemalloc.start()
        try:
            func(*args, **kwargs)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    def test_mask_raster_peak_below_one_band(self):
        """compute_mask_raster never holds as much as one band of the raster."""
        peak = self.peak(orthophoto.compute_mask_raster, self.source, self.cutline, self.path("mask.tif"))
        print("\ncompute_mask_raster tracemalloc peak: %.2f MiB (one band is %.0f MiB)" % (peak / MIB, self.ONE_BAND / MIB))
        self.assertLess(peak, self.ONE_BAND)

    def test_feather_raster_peak_below_one_band(self):
        """feather_raster never holds as much as one band of the raster."""
        peak = self.peak(orthophoto.feather_raster, self.source, self.path("feather.tif"))
        print("\nfeather_raster tracemalloc peak: %.2f MiB (one band is %.0f MiB)" % (peak / MIB, self.ONE_BAND / MIB))
        self.assertLess(peak, self.ONE_BAND)


import subprocess
import zipfile
from types import SimpleNamespace

from osgeo import gdal, osr

from modules import config as odm_config
from stages.odm_orthophoto import ODMOrthoPhotoStage


def write_ms_raster(path, data, gdal_dtype=gdal.GDT_Float32, origin_x=ORIGIN_X, origin_y=ORIGIN_Y,
                    pixel=PIXEL, block=256, nodata=None):
    """Write a tiled multi-band GeoTIFF with the last band marked as Alpha."""
    count, height, width = data.shape
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(path, width, height, count, gdal_dtype,
                    ["TILED=YES", "BLOCKXSIZE=%d" % block, "BLOCKYSIZE=%d" % block, "COMPRESS=DEFLATE"])
    ds.SetGeoTransform((origin_x, pixel, 0, origin_y, 0, -pixel))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32617)
    ds.SetProjection(srs.ExportToWkt())
    for idx in range(count):
        ds.GetRasterBand(idx + 1).WriteArray(data[idx])
    ds.GetRasterBand(count).SetColorInterpretation(gdal.GCI_AlphaBand)
    if nodata is not None:
        for idx in range(1, count + 1):
            ds.GetRasterBand(idx).SetNoDataValue(nodata)
    ds.FlushCache()
    ds = None


def synthetic_ms_float(width=512, height=512, bands=5):
    """Float32 reflectance-like bands in [0.05, 0.85] with empty 0 border and alpha."""
    data = np.zeros((bands, height, width), dtype=np.float32)
    margin = max(1, min(width, height) // 8)
    inner_w = width - 2 * margin
    grad = np.linspace(0.05, 0.85, inner_w, dtype=np.float32)
    for b in range(bands - 1):
        scale = 1.0 - 0.1 * b
        data[b, margin:height - margin, margin:width - margin] = grad[None, :] * scale
    data[bands - 1, margin:height - margin, margin:width - margin] = 255.0
    return data


def gdalinfo_text(path):
    return subprocess.run(["gdalinfo", path], check=True, capture_output=True, text=True).stdout


def band_nodata_lines(path):
    return [line.strip() for line in gdalinfo_text(path).splitlines() if "NoData" in line]


def kmz_entry_hashes(path):
    """Compare KMZ archive contents without ZIP member timestamps."""
    with zipfile.ZipFile(path) as zf:
        return {name: hashlib.sha256(zf.read(name)).hexdigest() for name in sorted(zf.namelist())}


def tree_hashes(root):
    result = {}
    for dirpath, _, filenames in os.walk(root):
        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root)
            result[rel] = sha256(full)
    return result


class FakePhoto:
    def __init__(self, thermal=False):
        self._thermal = thermal
        self.utc_time = None

    def is_thermal(self):
        return self._thermal


class FakeReconstruction:
    def __init__(self, photos):
        self.photos = photos

    def has_gcp(self):
        return False


class TestReflectanceNoData(OrthophotoTestCase):
    def make_args(self, **overrides):
        defaults = dict(
            radiometric_calibration="camera",
            crop=0,
            boundary="",
            orthophoto_no_tiled=False,
            orthophoto_compression="DEFLATE",
            max_concurrency=1,
            optimize_disk_space=False,
            orthophoto_png=False,
            orthophoto_kmz=False,
            tiles=False,
            cog=False,
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def make_tree(self):
        return SimpleNamespace(path=lambda *parts: os.path.join(self.tmp, *parts))

    def run_post(self, tif_path, tiles_dir, args, reconstruction):
        orthophoto.post_orthophoto_steps(
            args, "", tif_path, tiles_dir, resolution=50.0,
            reconstruction=reconstruction, tree=self.make_tree(), embed_gcp_meta=False,
        )

    def assert_same_bands(self, actual, expected, check_overviews=False):
        da = gdal.Open(actual)
        de = gdal.Open(expected)
        try:
            self.assertEqual(da.RasterCount, de.RasterCount)
            for idx in range(1, de.RasterCount + 1):
                ba = da.GetRasterBand(idx)
                be = de.GetRasterBand(idx)
                self.assertEqual(ba.GetColorInterpretation(), be.GetColorInterpretation())
                np.testing.assert_array_equal(ba.ReadAsArray(), be.ReadAsArray(), err_msg="band %d" % idx)
                if check_overviews:
                    self.assertEqual(ba.GetOverviewCount(), be.GetOverviewCount())
                    self.assertGreater(ba.GetOverviewCount(), 0)
                    for ovr in range(ba.GetOverviewCount()):
                        np.testing.assert_array_equal(
                            ba.GetOverview(ovr).ReadAsArray(),
                            be.GetOverview(ovr).ReadAsArray(),
                            err_msg="band %d overview %d" % (idx, ovr),
                        )
        finally:
            da = None
            de = None

    def test_calibrated_multispectral_sets_nodata_and_keeps_derived_outputs(self):
        data = synthetic_ms_float(256, 256, bands=5)
        marked_dir = os.path.join(self.tmp, "marked")
        base_dir = os.path.join(self.tmp, "base")
        os.makedirs(marked_dir)
        os.makedirs(base_dir)
        marked_tif = os.path.join(marked_dir, "odm_orthophoto.tif")
        base_tif = os.path.join(base_dir, "odm_orthophoto.tif")
        write_ms_raster(marked_tif, data)
        write_ms_raster(base_tif, data)

        recon = FakeReconstruction([FakePhoto(thermal=False)])
        self.run_post(marked_tif, os.path.join(marked_dir, "tiles"),
                      self.make_args(orthophoto_png=True, orthophoto_kmz=True, tiles=True), recon)
        self.run_post(base_tif, os.path.join(base_dir, "tiles"),
                      self.make_args(radiometric_calibration="none",
                                     orthophoto_png=True, orthophoto_kmz=True, tiles=True), recon)

        self.assertEqual(band_nodata_lines(marked_tif), ["NoData Value=0"] * 5)
        self.assertEqual(band_nodata_lines(base_tif), [])
        self.assert_same_bands(marked_tif, base_tif)

        self.assertEqual(sha256(os.path.join(marked_dir, "odm_orthophoto.png")),
                         sha256(os.path.join(base_dir, "odm_orthophoto.png")))
        self.assertEqual(kmz_entry_hashes(os.path.join(marked_dir, "odm_orthophoto.kmz")),
                         kmz_entry_hashes(os.path.join(base_dir, "odm_orthophoto.kmz")))
        self.assertEqual(tree_hashes(os.path.join(marked_dir, "tiles")),
                         tree_hashes(os.path.join(base_dir, "tiles")))

    def test_calibrated_multispectral_cog_and_build_overviews(self):
        parsed = odm_config.config(["--project-path", self.tmp, "--build-overviews"])
        self.assertTrue(parsed.cog)

        data = synthetic_ms_float(512, 512, bands=5)
        marked_tif = self.path("marked_cog.tif")
        base_tif = self.path("base_cog.tif")
        write_ms_raster(marked_tif, data)
        write_ms_raster(base_tif, data)

        recon = FakeReconstruction([FakePhoto(thermal=False)])
        self.run_post(marked_tif, self.path("t1"), self.make_args(cog=parsed.cog), recon)
        self.run_post(base_tif, self.path("t2"),
                      self.make_args(radiometric_calibration="none", cog=parsed.cog), recon)

        self.assertEqual(band_nodata_lines(marked_tif), ["NoData Value=0"] * 5)
        self.assertEqual(band_nodata_lines(base_tif), [])
        self.assertIn("Overviews: 256x256", gdalinfo_text(marked_tif))
        self.assert_same_bands(marked_tif, base_tif, check_overviews=True)

    def test_split_merge_preserves_nodata_and_keeps_derived_outputs(self):
        data = synthetic_ms_float(256, 256, bands=5)
        recon = FakeReconstruction([FakePhoto(thermal=False)])

        def run_split(radiometric_calibration, tag):
            work = os.path.join(self.tmp, tag)
            os.makedirs(work)
            pairs = []
            for idx, offset in enumerate((0.0, 64.0)):
                ortho = os.path.join(work, "sub%d.tif" % idx)
                feathered = os.path.join(work, "sub%d_feathered.tif" % idx)
                cut = os.path.join(work, "sub%d_cut.tif" % idx)
                ox = ORIGIN_X + offset * PIXEL
                write_ms_raster(ortho, data, origin_x=ox)
                write_ms_raster(cut, np.zeros_like(data), origin_x=ox)
                self.run_post(ortho, os.path.join(work, "sub%d_tiles" % idx),
                              self.make_args(radiometric_calibration=radiometric_calibration), recon)
                orthophoto.feather_raster(ortho, feathered, blend_distance=8)
                pairs.append((feathered, cut))

            merged = os.path.join(work, "odm_orthophoto.tif")
            orthophoto.merge(pairs, merged, orthophoto.get_orthophoto_vars(self.make_args()), max_workers=1)
            self.run_post(merged, os.path.join(work, "tiles"),
                          self.make_args(radiometric_calibration=radiometric_calibration,
                                         orthophoto_png=True, orthophoto_kmz=True, tiles=True, cog=True), recon)
            return work, pairs[0][0], merged

        marked_dir, marked_sub, marked_merged = run_split("camera", "split_marked")
        base_dir, _, base_merged = run_split("none", "split_base")

        self.assertEqual(band_nodata_lines(marked_sub), ["NoData Value=0"] * 5)
        self.assertEqual(band_nodata_lines(marked_merged), ["NoData Value=0"] * 5)
        self.assertEqual(band_nodata_lines(base_merged), [])
        self.assert_same_bands(marked_merged, base_merged)

        self.assertEqual(sha256(os.path.join(marked_dir, "odm_orthophoto.png")),
                         sha256(os.path.join(base_dir, "odm_orthophoto.png")))
        self.assertEqual(kmz_entry_hashes(os.path.join(marked_dir, "odm_orthophoto.kmz")),
                         kmz_entry_hashes(os.path.join(base_dir, "odm_orthophoto.kmz")))
        self.assertEqual(tree_hashes(os.path.join(marked_dir, "tiles")),
                         tree_hashes(os.path.join(base_dir, "tiles")))

    def test_integer_uncalibrated_and_thermal_are_unchanged(self):
        cases = [
            ("uint8", np.zeros((4, 128, 128), dtype=np.uint8), gdal.GDT_Byte, "camera", [FakePhoto(False)]),
            ("uint16", np.zeros((5, 128, 128), dtype=np.uint16), gdal.GDT_UInt16, "camera", [FakePhoto(False)]),
            ("uncalibrated", synthetic_ms_float(128, 128, bands=5), gdal.GDT_Float32, "none", [FakePhoto(False)]),
            ("mixed_thermal", synthetic_ms_float(128, 128, bands=5), gdal.GDT_Float32, "camera",
             [FakePhoto(False), FakePhoto(True)]),
            ("lwir_thermal", synthetic_ms_float(128, 128, bands=2), gdal.GDT_Float32, "camera", [FakePhoto(True)]),
        ]
        for label, data, gdal_dtype, cal, photos in cases:
            with self.subTest(case=label):
                tif = self.path("%s.tif" % label)
                write_ms_raster(tif, data, gdal_dtype=gdal_dtype)
                self.run_post(tif, self.path("%s_tiles" % label),
                              self.make_args(radiometric_calibration=cal), FakeReconstruction(photos))
                self.assertEqual(band_nodata_lines(tif), [])

    def test_generate_png_matches_unmarked_with_opaque_zero(self):
        """Report-style PNG preview after marking matches unmarked output even with opaque zero pixels."""
        data = synthetic_ms_float(256, 256, bands=5)
        # Place an opaque zero reflectance sample alongside the positive [0.1, 0.9] gradient.
        for b in range(4):
            data[b, 32:224, 32:224] = np.linspace(0.1, 0.9, 192, dtype=np.float32)[None, :]
            data[b, 100:110, 100:110] = 0.0
        data[4, 100:110, 100:110] = 255.0

        unmarked = self.path("report_unmarked.tif")
        marked = self.path("report_marked.tif")
        write_ms_raster(unmarked, data)
        write_ms_raster(marked, data)
        self.assertTrue(orthophoto.set_nodata_value(marked, 0))

        for label, outsize in (("full", None), ("preview", 128)):
            with self.subTest(size=label):
                png_unmarked = self.path("out_%s_unmarked.png" % label)
                png_marked = self.path("out_%s_marked.png" % label)
                orthophoto.generate_png(unmarked, png_unmarked, outsize=outsize)
                orthophoto.generate_png(marked, png_marked, outsize=outsize)
                self.assertEqual(sha256(png_marked), sha256(png_unmarked))
                self.assertEqual(band_nodata_lines(marked), ["NoData Value=0"] * 5)
                self.assertFalse(os.path.exists(marked + ".aux.xml"))

        cog_data = synthetic_ms_float(1024, 1024, bands=5)
        for b in range(4):
            cog_data[b, 64:960, 64:960] = np.linspace(0.05, 0.85, 896, dtype=np.float32)[None, :]
            # Odd pixel coordinate is omitted by NEAREST overviews, so exact
            # min/max scaling diverges from GDAL's approximate preview scaling.
            cog_data[b, 513, 513] = 10.0
            cog_data[b, 400:410, 400:410] = 0.0
        cog_data[4, 400:410, 400:410] = 255.0

        cog_unmarked = self.path("report_cog_unmarked.tif")
        cog_marked = self.path("report_cog_marked.tif")
        write_ms_raster(cog_unmarked, cog_data)
        write_ms_raster(cog_marked, cog_data)
        recon = FakeReconstruction([FakePhoto(thermal=False)])
        self.run_post(cog_unmarked, self.path("ct1"),
                      self.make_args(radiometric_calibration="none", cog=True), recon)
        self.run_post(cog_marked, self.path("ct2"),
                      self.make_args(radiometric_calibration="camera", cog=True), recon)
        ds = gdal.Open(cog_unmarked)
        try:
            self.assertGreaterEqual(ds.GetRasterBand(1).GetOverviewCount(), 2)
            _, approx_max = ds.GetRasterBand(1).ComputeRasterMinMax(1)
            self.assertLess(approx_max, 1.0)
        finally:
            ds = None
        png_cog_unmarked = self.path("cog_preview_unmarked.png")
        png_cog_marked = self.path("cog_preview_marked.png")
        orthophoto.generate_png(cog_unmarked, png_cog_unmarked, outsize=128)
        orthophoto.generate_png(cog_marked, png_cog_marked, outsize=128)
        self.assertEqual(sha256(png_cog_marked), sha256(png_cog_unmarked))
        self.assertEqual(band_nodata_lines(cog_marked), ["NoData Value=0"] * 5)
        self.assertFalse(os.path.exists(cog_marked + ".aux.xml"))

    def test_split_merge_crop_only_clears_and_restores_nodata(self):
        """A crop-only split merge matches the unmarked crop and keeps NoData Value=0."""
        data = synthetic_ms_float(256, 256, bands=5)
        recon = FakeReconstruction([FakePhoto(thermal=False)])
        bounds_path = self.path("crop_bounds.gpkg")
        crop_poly = [(40, 40), (260, 40), (260, 200), (40, 200)]
        write_cutline(bounds_path, crop_poly, crop_poly)

        def run_crop_split(cal, tag):
            work = os.path.join(self.tmp, tag)
            os.makedirs(work)
            pairs = []
            for idx, offset in enumerate((0.0, 64.0)):
                ortho = os.path.join(work, "sub%d.tif" % idx)
                feathered = os.path.join(work, "sub%d_feathered.tif" % idx)
                cut = os.path.join(work, "sub%d_cut.tif" % idx)
                ox = ORIGIN_X + offset * PIXEL
                write_ms_raster(ortho, data, origin_x=ox)
                write_ms_raster(cut, np.zeros_like(data), origin_x=ox)
                self.run_post(ortho, os.path.join(work, "sub%d_tiles" % idx),
                              self.make_args(radiometric_calibration=cal), recon)
                orthophoto.feather_raster(ortho, feathered, blend_distance=8)
                pairs.append((feathered, cut))

            merged = os.path.join(work, "odm_orthophoto.tif")
            orthophoto.merge(pairs, merged, orthophoto.get_orthophoto_vars(self.make_args()), max_workers=1)
            orthophoto.post_orthophoto_steps(
                self.make_args(radiometric_calibration=cal, crop=1),
                bounds_path, merged, os.path.join(work, "tiles"),
                resolution=50.0, reconstruction=recon, tree=self.make_tree(), embed_gcp_meta=False,
            )
            return merged

        marked_merged = run_crop_split("camera", "crop_split_marked")
        base_merged = run_crop_split("none", "crop_split_base")

        with rasterio.open(marked_merged) as ds:
            self.assertLess(ds.width, 320)
            self.assertLess(ds.height, 256)
        self.assertEqual(band_nodata_lines(marked_merged), ["NoData Value=0"] * 5)
        self.assertEqual(band_nodata_lines(base_merged), [])
        self.assert_same_bands(marked_merged, base_merged)

    def test_non_georeferenced_stage_sets_nodata_only_for_reflectance(self):
        """ODMOrthoPhotoStage marks non-georeferenced reflectance renders and skips others."""
        data = synthetic_ms_float(128, 128, bands=5)

        class NonGeoPhoto(FakePhoto):
            def __init__(self, thermal=False, band_name="RGB"):
                super().__init__(thermal=thermal)
                self.band_name = band_name

        class NonGeoReconstruction(FakeReconstruction):
            multi_camera = []

            def is_georeferenced(self):
                return False

            def has_gcp(self):
                return False

        cases = [
            ("calibrated_ms", "camera", [NonGeoPhoto(False, "Red")], ["NoData Value=0"] * 5),
            ("uncalibrated", "none", [NonGeoPhoto(False, "Red")], []),
            ("thermal", "camera", [NonGeoPhoto(True, "LWIR")], []),
        ]
        for label, cal, photos, expected in cases:
            with self.subTest(case=label):
                out_dir = os.path.join(self.tmp, "stage_%s" % label)
                os.makedirs(out_dir)
                render = os.path.join(out_dir, "odm_orthophoto_render.tif")
                tif = os.path.join(out_dir, "odm_orthophoto.tif")
                tree = SimpleNamespace(
                    odm_orthophoto=out_dir,
                    odm_orthophoto_tif=tif,
                    odm_orthophoto_render=render,
                    odm_orthophoto_log=os.path.join(out_dir, "log.txt"),
                    odm_orthophoto_corners=os.path.join(out_dir, "corners.txt"),
                    orthophoto_tiles=os.path.join(out_dir, "tiles"),
                    odm_texturing=out_dir,
                    odm_25dtexturing=out_dir,
                    odm_textured_model_obj="model.obj",
                    opensfm_reconstruction=os.path.join(out_dir, "recon.json"),
                )
                args = self.make_args(
                    radiometric_calibration=cal,
                    skip_orthophoto=False,
                    orthophoto_resolution=50.0,
                    ignore_gsd=False,
                    use_3dmesh=False,
                )
                stage = ODMOrthoPhotoStage("odm_orthophoto", args)
                recon = NonGeoReconstruction(photos)

                def fake_run(cmd, env_vars=None):
                    write_ms_raster(render, data)

                with mock.patch("stages.odm_orthophoto.gsd.cap_resolution", return_value=50.0), \
                     mock.patch("stages.odm_orthophoto.system.run", side_effect=fake_run), \
                     mock.patch("stages.odm_orthophoto.pseudogeo.add_pseudo_georeferencing"):
                    stage.process(args, {"tree": tree, "reconstruction": recon, "large": False})

                self.assertTrue(os.path.isfile(tif))
                self.assertEqual(band_nodata_lines(tif), expected)

    def test_gdal_nodata_errors_raise(self):
        """GDAL open or mutation failures raise RuntimeError instead of succeeding silently."""
        missing = self.path("missing.tif")
        with self.assertRaises(RuntimeError):
            orthophoto.set_nodata_value(missing, 0)
        with self.assertRaises(RuntimeError):
            orthophoto.clear_nodata_value(missing, 0)

        data = synthetic_ms_float(64, 64, bands=5)
        tif = self.path("err.tif")
        write_ms_raster(tif, data)

        with mock.patch.object(gdal.Band, "SetNoDataValue", return_value=gdal.CE_Failure):
            with self.assertRaises(RuntimeError):
                orthophoto.set_nodata_value(tif, 0)

        self.assertTrue(orthophoto.set_nodata_value(tif, 0))
        with mock.patch.object(gdal.Band, "DeleteNoDataValue", return_value=gdal.CE_Failure):
            with self.assertRaises(RuntimeError):
                orthophoto.clear_nodata_value(tif, 0)


if __name__ == '__main__':
    unittest.main()
