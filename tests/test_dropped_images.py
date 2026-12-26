import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

import numpy as np
from PIL import Image
import rasterio
from rasterio.errors import RasterioError

from modules import config, get_image_size
from stages.dataset import ODMLoadDatasetStage

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


def write_tiff(path, bands, width=16, height=16):
    data = np.zeros((bands, height, width), dtype=np.uint8)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=bands,
        dtype="uint8",
    ) as dst:
        dst.write(data)


def write_jpeg(path, width=64, height=48):
    Image.new("RGB", (width, height), (10, 20, 30)).save(path, format="JPEG")


def pillow_error(path):
    with Image.open(path):
        raise AssertionError("Expected Pillow to fail opening %s" % path)


class TestDroppedImages(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        self.project = os.path.join(self.tmp, "project")
        self.images_dir = os.path.join(self.project, "images")
        os.makedirs(self.images_dir)

        self.args = config.config(["--project-path", self.tmp, "--max-concurrency", "1", "project"])
        self.args.project_path = os.path.join(self.args.project_path, self.args.name)

    def run_stage(self):
        stage = ODMLoadDatasetStage("dataset", self.args, progress=5.0)
        outputs = {}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            stage.process(self.args, outputs)
        warnings = []
        for line in buf.getvalue().splitlines():
            clean = ANSI_ESCAPE_RE.sub("", line)
            if clean.startswith("[WARNING] "):
                warnings.append(clean[len("[WARNING] "):])
        return outputs["reconstruction"].photos, warnings

    def reader_reason(self, path):
        with self.assertRaises(Exception) as ctx:
            pillow_error(path)
        reason = str(ctx.exception)
        self.assertTrue(reason)
        return reason

    def test_six_band_tiff_reports_band_count_and_advice(self):
        write_tiff(os.path.join(self.images_dir, "stacked.tif"), bands=6)
        write_tiff(os.path.join(self.images_dir, "four_bands.tif"), bands=4)
        write_jpeg(os.path.join(self.images_dir, "good.jpg"))

        photos, warnings = self.run_stage()

        self.assertEqual(sorted(p.filename for p in photos), ["four_bands.tif", "good.jpg"])
        dropped = [m for m in warnings if m.startswith("stacked.tif will not be used: ")]
        self.assertEqual(len(dropped), 1, warnings)
        self.assertIn("6 bands", dropped[0])
        self.assertIn("one file for each band", dropped[0])
        self.assertNotIn("corrupted", dropped[0].lower())

    def test_empty_cutoff_and_unreadable_tiff_report_reader_reason(self):
        write_jpeg(os.path.join(self.images_dir, "good.jpg"))
        empty_jpg = os.path.join(self.images_dir, "empty.jpg")
        open(empty_jpg, "wb").close()

        cutoff_jpg = os.path.join(self.images_dir, "cutoff.jpg")
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (10, 20, 30)).save(buf, format="JPEG")
        with open(cutoff_jpg, "wb") as f:
            f.write(buf.getvalue()[:20])

        unreadable_tif = os.path.join(self.images_dir, "unreadable.tif")
        with open(unreadable_tif, "wb") as f:
            f.write(b"II*\x00broken")

        # Confirm the TIFF also fails the rasterio band probe.
        with self.assertRaises((RasterioError, OSError)):
            with rasterio.open(unreadable_tif):
                pass

        expected = {
            "empty.jpg": self.reader_reason(empty_jpg),
            "cutoff.jpg": self.reader_reason(cutoff_jpg),
            "unreadable.tif": self.reader_reason(unreadable_tif),
        }

        photos, warnings = self.run_stage()

        self.assertEqual([p.filename for p in photos], ["good.jpg"])
        for name, expected_reason in expected.items():
            with self.subTest(name=name):
                prefix = "%s seems corrupted and will not be used: " % name
                matched = [m for m in warnings if m.startswith(prefix)]
                self.assertEqual(len(matched), 1, warnings)
                self.assertIn(expected_reason, matched[0])

    def test_other_format_named_tif_is_left_out(self):
        for name, fmt in [("photo.tif", "PNG"), ("photo.TIFF", "JPEG")]:
            Image.new("RGB", (64, 48)).save(os.path.join(self.images_dir, name), format=fmt)
        write_tiff(os.path.join(self.images_dir, "good.tif"), bands=3)
        with rasterio.open(os.path.join(self.images_dir, "big_endian.tif"), "w", driver="GTiff", height=16, width=16,
                           count=1, dtype="uint8", ENDIANNESS="BIG", BIGTIFF="YES") as dst:
            dst.write(np.zeros((1, 16, 16), dtype=np.uint8))

        photos, warnings = self.run_stage()

        self.assertEqual(sorted(p.filename for p in photos), ["big_endian.tif", "good.tif"])
        self.assertIn("photo.tif will not be used: its name ends in .tif, but the file is not a TIFF", warnings)
        self.assertIn("photo.TIFF will not be used: its name ends in .TIFF, but the file is not a TIFF", warnings)

    def test_other_format_named_tif_in_images_database_is_left_out(self):
        write_tiff(os.path.join(self.images_dir, "good.tif"), bands=3)
        write_jpeg(os.path.join(self.images_dir, "good.jpg"))
        photos, _ = self.run_stage()
        self.assertEqual(sorted(p.filename for p in photos), ["good.jpg", "good.tif"])

        Image.new("RGB", (64, 48)).save(os.path.join(self.images_dir, "photo.tif"), format="PNG")
        with open(os.path.join(self.images_dir, "ppm.TIFF"), "wb") as f:
            f.write(b"P6\n2 2\n255\n" + b"\x00" * 12)

        database = os.path.join(self.project, "images.json")
        with open(database, "r") as f:
            entries = json.load(f)
        template = next(entry for entry in entries if entry["filename"] == "good.tif")
        for name in ("photo.tif", "ppm.TIFF"):
            entries.append(dict(template, filename=name))
        with open(database, "w") as f:
            json.dump(entries, f)

        photos, warnings = self.run_stage()

        self.assertEqual(sorted(p.filename for p in photos), ["good.jpg", "good.tif"])
        self.assertIn("photo.tif will not be used: its name ends in .tif, but the file is not a TIFF", warnings)
        self.assertIn("ppm.TIFF will not be used: its name ends in .TIFF, but the file is not a TIFF", warnings)


    def test_band_count_is_read_from_tiff_only(self):
        png = os.path.join(self.images_dir, "photo.tif")
        Image.new("RGB", (64, 48)).save(png, format="PNG")
        tiff = os.path.join(self.images_dir, "six.tif")
        write_tiff(tiff, bands=6)

        self.assertIsNone(get_image_size._tiff_band_count(png))
        self.assertEqual(get_image_size._tiff_band_count(tiff), 6)

    def test_filename_with_percent_is_logged_as_text(self):
        write_jpeg(os.path.join(self.images_dir, "good.jpg"))
        name = "bad%s.jpg"
        path = os.path.join(self.images_dir, name)
        open(path, "wb").close()
        expected_reason = self.reader_reason(path)

        photos, warnings = self.run_stage()

        self.assertEqual([p.filename for p in photos], ["good.jpg"])
        prefix = "%s seems corrupted and will not be used: " % name
        matched = [m for m in warnings if m.startswith(prefix)]
        self.assertEqual(len(matched), 1, warnings)
        self.assertIn(expected_reason, matched[0])

    def test_load_images_database_rejects_unreadable_and_non_list_json(self):
        from modules import system
        from stages.dataset import load_images_database
        from stages.odm_app import _has_invalid_saved_photo

        db_path = os.path.join(self.project, "images.json")
        for payload in (b"\xff\xfe", b"", b"\n  \t\r\n", b"{", b"{}", b'"text"', b"123", b"null"):
            with self.subTest(payload=payload):
                with open(db_path, "wb") as f:
                    f.write(payload)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertFalse(_has_invalid_saved_photo(self.project))
                self.assertIn("Cannot read saved photo list", buf.getvalue())
                with self.assertRaises(system.ExitException) as ctx:
                    load_images_database(db_path, self.images_dir)
                self.assertIn("Cannot read saved photo list", str(ctx.exception))
                self.assertIn("images.json", str(ctx.exception))

        opensfm_dir = os.path.join(self.project, "opensfm")
        os.makedirs(opensfm_dir, exist_ok=True)
        list_path = os.path.join(opensfm_dir, "image_list.txt")
        for payload in (b"", b"\n  \t\r\n"):
            with self.subTest(list_payload=payload):
                with open(db_path, "w", encoding="utf-8") as f:
                    f.write("[]")
                with open(list_path, "wb") as f:
                    f.write(payload)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertFalse(_has_invalid_saved_photo(self.project))
                self.assertIn("Cannot read saved photo list", buf.getvalue())
                self.assertIn("image_list.txt", buf.getvalue())

        for payload in (b"[123]", b"[null]"):
            with self.subTest(payload=payload):
                with open(db_path, "wb") as f:
                    f.write(payload)
                with self.assertRaises(system.ExitException) as ctx:
                    load_images_database(db_path, self.images_dir)
                self.assertIn("Cannot read saved photo list", str(ctx.exception))
                self.assertIn("images.json", str(ctx.exception))

    def test_saved_photo_lists_are_read_as_utf8(self):
        import builtins
        from stages.dataset import load_images_database
        from stages.odm_app import _has_invalid_saved_photo

        db_path = os.path.join(self.project, "images.json")
        opensfm_dir = os.path.join(self.project, "opensfm")
        os.makedirs(opensfm_dir, exist_ok=True)
        list_path = os.path.join(opensfm_dir, "image_list.txt")

        # Raw UTF-8 sequence for U+0081 is invalid under cp1252.
        with open(db_path, "wb") as f:
            f.write(b'[{"filename": "p\xc2\x81.jpg"}]')
        with open(list_path, "wb") as f:
            f.write(b"../images/p\xc2\x81.jpg\n")

        real_open = builtins.open

        def cp1252_default_open(file, mode="r", *args, **kwargs):
            if "b" not in mode and len(args) < 2 and "encoding" not in kwargs:
                kwargs["encoding"] = "cp1252"
            return real_open(file, mode, *args, **kwargs)

        buf = io.StringIO()
        with mock.patch("builtins.open", cp1252_default_open), contextlib.redirect_stdout(buf):
            photos = load_images_database(db_path, self.images_dir)
            invalid = _has_invalid_saved_photo(self.project)

        self.assertFalse(invalid)
        self.assertEqual([p.filename for p in photos], ["p\u0081.jpg"])
        self.assertNotIn("Cannot read saved photo list", buf.getvalue())

    def test_good_images_do_not_open_rasterio(self):
        good_jpg = os.path.join(self.images_dir, "good.jpg")
        four_band_tif = os.path.join(self.images_dir, "four_bands.tif")
        write_jpeg(good_jpg)
        write_tiff(four_band_tif, bands=4)

        with mock.patch("rasterio.open") as rasterio_open:
            self.assertEqual(get_image_size.get_image_size(good_jpg), (64, 48))
            self.assertEqual(get_image_size.get_image_size(four_band_tif), (16, 16))
        rasterio_open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
