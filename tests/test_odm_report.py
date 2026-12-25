import json
import os
import shlex
import shutil
import tempfile
import unittest
from unittest import mock

import numpy as np
import rasterio
from rasterio.transform import from_origin

from modules import config, system, types
from modules.journal import RunJournal
from stages.odm_report import ODMReport


def write_dem(path, base=0):
    y, x = np.mgrid[0:10, 0:10]
    data = (x + y + base).astype(np.float32)
    with rasterio.open(
            path, "w", driver="GTiff", width=10, height=10, count=1,
            dtype="float32", nodata=-9999, crs="EPSG:32617",
            transform=from_origin(500000, 4400000, 1.0, 1.0)) as dst:
        dst.write(data, 1)


class FakeReconstruction:
    def is_georeferenced(self):
        return False

    def has_gcp(self):
        return False


class FakeReport:
    def __init__(self, data, odm_stats):
        self.data = data
        self.odm_stats = odm_stats

    def generate_report(self):
        pass

    def save_report(self, filename):
        stats_dir = os.path.join(self.data, "stats")
        os.makedirs(stats_dir, exist_ok=True)
        with open(os.path.join(stats_dir, filename), "wb") as f:
            f.write(b"%PDF-1.4\n")
            f.write(json.dumps(self.odm_stats).encode())


class TestODMReportDemPreview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        self.project = os.path.join(self.tmp.name, "project")
        args = config.config([
            "--project-path", self.tmp.name,
            "--dsm", "--dtm", "--crop", "0",
            "project",
        ])
        args.project_path = self.project
        self.args = args
        self.tree = types.ODM_Tree(self.project, None)

        self.stats_dir = os.path.join(self.tree.opensfm, "stats")
        self.dem_dir = self.tree.path("odm_dem")
        os.makedirs(self.tree.odm_report)
        os.makedirs(self.stats_dir)
        os.makedirs(self.tree.odm_georeferencing)
        os.makedirs(self.dem_dir)

        with open(os.path.join(self.tree.odm_report, "shots.geojson"), "w") as f:
            f.write("{}")
        with open(os.path.join(self.tree.odm_report, "camera_mappings.npz"), "wb") as f:
            f.write(b"")
        with open(os.path.join(self.stats_dir, "stats.json"), "w") as f:
            f.write("{}")
        with open(self.tree.opensfm_reconstruction, "w") as f:
            json.dump([{"points": {}, "shots": {}, "cameras": {}}], f)
        with open(self.tree.odm_georeferencing_model_laz, "wb") as f:
            f.write(b"")
        info_path = os.path.join(
            self.tree.odm_georeferencing, "odm_georeferenced_model.info.json"
        )
        with open(info_path, "w") as f:
            json.dump({
                "stats": {
                    "bbox": {
                        "native": {
                            "bbox": {"minx": 0, "maxx": 10, "miny": 0, "maxy": 10}
                        }
                    }
                }
            }, f)

        self.dsm_file = os.path.join(self.dem_dir, "dsm.tif")
        self.dtm_file = os.path.join(self.dem_dir, "dtm.tif")
        write_dem(self.dsm_file)
        write_dem(self.dtm_file)

    def run_report(self, fake_run, journal=None):
        stage = ODMReport("odm_report", self.args, progress=90.0)
        stage.journal = journal
        outputs = {
            "tree": self.tree,
            "reconstruction": FakeReconstruction(),
            "start_time": system.now_raw(),
        }
        with mock.patch("modules.system.run", side_effect=fake_run), \
                mock.patch("modules.osfm.DataSet", side_effect=lambda path: path), \
                mock.patch("modules.osfm.report.Report", FakeReport), \
                mock.patch("modules.log.WARNING") as warn:
            stage.process(self.args, outputs)
        return [c.args[0] for c in warn.call_args_list if c.args]

    def reported_dsm_range(self):
        """Run the report stage, return min and max of the DSM from the report."""
        self.run_report(self.make_fake_run([]))
        with open(os.path.join(self.tree.odm_report, "report.pdf"), "rb") as f:
            stats = json.loads(f.read().split(b"\n", 1)[1])["dsm_statistics"]
        return stats["min"], stats["max"]

    def make_fake_run(self, commands, fail_dsm_step=None):
        def fake_run(cmd):
            commands.append(cmd)
            parts = shlex.split(cmd)
            if parts[0] == "pdal":
                return
            if parts[0] == "gdaldem" and parts[1] == "color-relief":
                out = parts[4]
                with open(out, "wb") as f:
                    f.write(b"color")
                return
            if parts[0] == "gdaldem" and parts[1] == "hillshade":
                out = parts[3]
                if fail_dsm_step == "hillshade" and "dsm.preview" in out:
                    raise RuntimeError("hillshade failed")
                with open(out, "wb") as f:
                    f.write(b"hillshade")
                return
            if len(parts) >= 5 and parts[1].endswith("hsv_merge.py"):
                with open(parts[4], "wb") as f:
                    f.write(b"merged")
                return
            if parts[0] == "gdal_translate":
                if "-of" in parts:
                    src, dst = parts[6], parts[7]
                    with open(dst, "wb") as f:
                        f.write(b"png")
                    if fail_dsm_step == "to_png" and dst.endswith("dsm.png"):
                        raise RuntimeError("png failed")
                else:
                    src, dst = parts[4], parts[5]
                    if fail_dsm_step == "resize" and src == self.dsm_file:
                        with open(dst, "wb") as f:
                            f.write(b"partial")
                        raise RuntimeError("resize failed")
                    shutil.copyfile(src, dst)
                return
            raise AssertionError("Unexpected command: %s" % cmd)

        return fake_run

    def test_processing_time_includes_the_starts_before_a_stop(self):
        journal = RunJournal(self.project, config.processopts)
        journal.earlier_seconds = {"opensfm": 3000, "openmvs": 600}
        self.run_report(self.make_fake_run([]), journal)
        with open(os.path.join(self.tree.odm_report, "stats.json")) as f:
            statistics = json.load(f)["odm_processing_statistics"]
        self.assertAlmostEqual(statistics["total_time"], 3600, delta=60)

    def test_successful_previews_keep_only_their_statistics(self):
        self.run_report(self.make_fake_run([]))

        self.assertTrue(os.path.isfile(os.path.join(self.stats_dir, "dsm.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.stats_dir, "dtm.png")))
        # The golden comparison of the release builds names
        # odm_dem/dsm.preview.tif.aux.xml: it is an output, not a leftover.
        self.assertEqual(sorted(os.listdir(self.dem_dir)), [
            "dsm.preview.tif.aux.xml",
            "dsm.tif",
            "dtm.preview.tif.aux.xml",
            "dtm.tif",
        ])

    def test_rerun_reports_statistics_of_new_dem(self):
        self.assertEqual(self.reported_dsm_range(), (0, 18))

        write_dem(self.dsm_file, base=100)
        self.args.rerun = "odm_report"
        self.assertEqual(self.reported_dsm_range(), (100, 118))

    def test_hillshade_failure_skips_dsm_preview_and_finishes(self):
        stale_dsm_png = os.path.join(self.stats_dir, "dsm.png")
        stale_dsm_aux = stale_dsm_png + ".aux.xml"
        with open(stale_dsm_png, "wb") as f:
            f.write(b"stale")
        with open(stale_dsm_aux, "wb") as f:
            f.write(b"stale")
        commands = []
        warnings = self.run_report(self.make_fake_run(commands, fail_dsm_step="hillshade"))

        self.assertFalse(any('"None"' in cmd for cmd in commands))
        self.assertTrue(any("Cannot generate colored hillshade" in w for w in warnings))
        self.assertTrue(any("Cannot generate DSM preview" in w for w in warnings))
        self.assertFalse(os.path.exists(stale_dsm_png))
        self.assertFalse(os.path.exists(stale_dsm_aux))
        self.assertTrue(os.path.isfile(os.path.join(self.stats_dir, "dtm.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.tree.odm_report, "report.pdf")))
        self.assertEqual(sorted(os.listdir(self.dem_dir)), ["dsm.tif", "dtm.preview.tif.aux.xml", "dtm.tif"])

    def test_cleanup_error_warns_and_finishes(self):
        stale_dsm_png = os.path.join(self.stats_dir, "dsm.png")
        stale_dsm_aux = stale_dsm_png + ".aux.xml"
        with open(stale_dsm_png, "wb") as f:
            f.write(b"stale")
        with open(stale_dsm_aux, "wb") as f:
            f.write(b"stale")
        blocked_path = os.path.join(self.dem_dir, "dsm.preview.tif")
        real_remove = os.remove

        def fake_remove(path):
            if path == blocked_path:
                raise PermissionError("denied")
            real_remove(path)

        commands = []
        with mock.patch("os.remove", side_effect=fake_remove):
            warnings = self.run_report(self.make_fake_run(commands, fail_dsm_step="hillshade"))

        self.assertTrue(any("Cannot remove temporary file %s" % blocked_path in w for w in warnings))
        self.assertTrue(any("Cannot generate DSM preview" in w for w in warnings))
        self.assertFalse(os.path.exists(stale_dsm_png))
        self.assertFalse(os.path.exists(stale_dsm_aux))
        self.assertTrue(os.path.isfile(os.path.join(self.stats_dir, "dtm.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.tree.odm_report, "report.pdf")))
        self.assertEqual(sorted(os.listdir(self.dem_dir)), ["dsm.preview.tif", "dsm.tif", "dtm.preview.tif.aux.xml", "dtm.tif"])

    def test_png_failure_cleans_up_and_finishes(self):
        commands = []
        warnings = self.run_report(self.make_fake_run(commands, fail_dsm_step="to_png"))

        self.assertTrue(any("Cannot generate DSM preview" in w for w in warnings))
        self.assertFalse(os.path.exists(os.path.join(self.stats_dir, "dsm.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.stats_dir, "dtm.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.tree.odm_report, "report.pdf")))
        self.assertEqual(sorted(os.listdir(self.dem_dir)), ["dsm.tif", "dtm.preview.tif.aux.xml", "dtm.tif"])

    def test_resize_failure_cleans_up_and_finishes(self):
        commands = []
        warnings = self.run_report(self.make_fake_run(commands, fail_dsm_step="resize"))

        self.assertTrue(any("Cannot generate DSM preview" in w for w in warnings))
        self.assertFalse(os.path.exists(os.path.join(self.stats_dir, "dsm.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.stats_dir, "dtm.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.tree.odm_report, "report.pdf")))
        self.assertEqual(sorted(os.listdir(self.dem_dir)), ["dsm.tif", "dtm.preview.tif.aux.xml", "dtm.tif"])


if __name__ == "__main__":
    unittest.main()
