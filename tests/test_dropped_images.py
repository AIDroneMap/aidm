import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

import numpy as np
from PIL import Image
import rasterio

from modules import config, get_image_size
from stages.dataset import ODMLoadDatasetStage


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
        with mock.patch("stages.dataset.log.WARNING") as warning:
            stage.process(self.args, outputs)
        messages = [c.args[0] for c in warning.call_args_list if c.args]
        return outputs["reconstruction"].photos, messages

    def test_six_band_tiff_reports_band_count_and_advice(self):
        write_tiff(os.path.join(self.images_dir, "stacked.tif"), bands=6)
        write_tiff(os.path.join(self.images_dir, "four_bands.tif"), bands=4)
        write_jpeg(os.path.join(self.images_dir, "good.jpg"))

        photos, warnings = self.run_stage()

        self.assertEqual(sorted(p.filename for p in photos), ["four_bands.tif", "good.jpg"])
        dropped = [m for m in warnings if m.startswith("stacked.tif will not be used")]
        self.assertEqual(len(dropped), 1, warnings)
        self.assertIn("6 bands", dropped[0])
        self.assertIn("one file for each band", dropped[0])
        self.assertNotIn("corrupted", dropped[0].lower())

    def test_empty_and_cutoff_images_report_reader_reason(self):
        write_jpeg(os.path.join(self.images_dir, "good.jpg"))
        open(os.path.join(self.images_dir, "empty.jpg"), "wb").close()

        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (10, 20, 30)).save(buf, format="JPEG")
        with open(os.path.join(self.images_dir, "cutoff.jpg"), "wb") as f:
            f.write(buf.getvalue()[:20])

        photos, warnings = self.run_stage()

        self.assertEqual([p.filename for p in photos], ["good.jpg"])
        for name in ("empty.jpg", "cutoff.jpg"):
            with self.subTest(name=name):
                prefix = "%s seems corrupted and will not be used: " % name
                matched = [m for m in warnings if m.startswith(prefix)]
                self.assertEqual(len(matched), 1, warnings)
                reason = matched[0][len(prefix):].strip()
                self.assertTrue(reason, matched[0])
                self.assertNotIn("NoneType", reason)

    def test_filename_with_percent_is_logged_as_text(self):
        write_jpeg(os.path.join(self.images_dir, "good.jpg"))
        name = "bad%s.jpg"
        open(os.path.join(self.images_dir, name), "wb").close()

        photos, warnings = self.run_stage()

        self.assertEqual([p.filename for p in photos], ["good.jpg"])
        prefix = "%s seems corrupted and will not be used: " % name
        matched = [m for m in warnings if m.startswith(prefix)]
        self.assertEqual(len(matched), 1, warnings)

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
