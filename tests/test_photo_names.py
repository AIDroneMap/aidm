"""Photos whose names the compiled tools cannot open on Windows stop the job in the dataset stage."""
import contextlib
import ctypes
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from PIL import Image

from modules import config, system
from modules.photo import ODM_Photo
from stages import dataset


@unittest.skipIf(sys.platform == "win32", "stands in for Windows on POSIX")
class TestPhotoNames(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = os.path.join(self.tmp, "project")
        self.images = os.path.join(self.project, "images")
        os.makedirs(self.images)

    def add(self, *names):
        for name in names:
            Image.new("RGB", (64, 48), (10, 20, 30)).save(os.path.join(self.images, name), format="JPEG")

    def args(self, *options):
        with mock.patch.object(config, "args", None):
            args = config.config(["--project-path", self.tmp, "--max-concurrency", "1", *options, "project"])
        args.project_path = self.project
        return args

    def run_stage(self, *options, platform="win32", code_page=1252):
        """Run the dataset stage as on a system with this code page, and return the names of its photos"""
        args = self.args(*options)
        windll = mock.Mock()
        windll.kernel32.GetACP.return_value = code_page
        outputs = {}
        with mock.patch.object(sys, "platform", platform), \
                mock.patch.object(ctypes, "windll", windll, create=True), \
                contextlib.redirect_stdout(io.StringIO()):
            dataset.ODMLoadDatasetStage("dataset", args, progress=5.0).process(args, outputs)
        return sorted(p.filename for p in outputs["reconstruction"].photos)

    def assert_stops(self, *options, names):
        with self.assertRaises(system.ExitException) as raised:
            self.run_stage(*options)
        self.assertIn(names + ". Their names", str(raised.exception))

    def test_photo_name_outside_ascii_stops(self):
        self.add("café.jpg", "plain.jpg")
        self.assert_stops(names="Cannot use 1 of the photos: café.jpg")
        # The next start reads the photos again, so a new name is enough
        self.assertFalse(os.path.exists(os.path.join(self.project, "images.json")))
        os.rename(os.path.join(self.images, "café.jpg"), os.path.join(self.images, "cafe.jpg"))
        self.assertEqual(self.run_stage(), ["cafe.jpg", "plain.jpg"])

    def test_message_names_the_first_photos_and_counts_the_rest(self):
        self.add("é1.jpg", "é2.jpg", "é3.jpg", "é4.jpg", "日本.jpg", "plain.jpg")
        self.assert_stops(names="Cannot use 5 of the photos: é1.jpg, é2.jpg, é3.jpg and 2 more")

    def test_stops_before_masks_are_made(self):
        self.add("café.jpg")
        with mock.patch.object(dataset.ai, "get_model", side_effect=AssertionError("made masks")):
            self.assert_stops("--sky-removal", "--bg-removal", names="café.jpg")

    def test_saved_photo_list_stops_too(self):
        self.add("café.jpg", "plain.jpg")
        self.run_stage("--end-with", "opensfm")
        self.assertTrue(os.path.exists(os.path.join(self.project, "images.json")))
        self.assert_stops(names="café.jpg")

    def test_other_systems_keep_the_photos(self):
        self.add("café.jpg", "plain.jpg")
        for platform, code_page in (("win32", 65001), ("linux", None), ("darwin", None)):
            with self.subTest(platform=platform, code_page=code_page):
                self.assertEqual(self.run_stage("--rerun-all", platform=platform, code_page=code_page), ["café.jpg", "plain.jpg"])

    def test_files_that_the_engine_leaves_out_stop_nothing(self):
        self.add("plain.jpg", "other_é_mask.jpg")
        open(os.path.join(self.images, "corrupted_é.jpg"), "wb").close()
        with open(os.path.join(self.images, "notes_é.txt"), "w", encoding="utf-8") as f:
            f.write("text")
        with open(os.path.join(self.images, "broken_é.mp4"), "wb") as f:
            f.write(b"no video")
        with mock.patch.object(dataset, "extract_subtitles"): # It would download a program
            self.assertEqual(self.run_stage(), ["plain.jpg"])

    def test_stops_only_a_run_that_opens_the_photos_by_name(self):
        self.add("café.jpg", "plain.jpg")
        for options, stops in (
            (["--end-with", "opensfm"], False),
            (["--end-with", "openmvs"], True),
            (["--rerun", "opensfm"], False),
            (["--fast-orthophoto", "--end-with", "odm_meshing"], False),
            (["--fast-orthophoto", "--end-with", "mvs_texturing"], True),
            (["--fast-orthophoto"], True),
        ):
            with self.subTest(options=options):
                if stops:
                    self.assert_stops(*options, names="café.jpg")
                else:
                    self.assertEqual(self.run_stage(*options), ["café.jpg", "plain.jpg"])

    def check(self, photos, *options):
        """Run check_photo_names() on (name, band, has a position) and return whether it stops"""
        objects = []
        for i, (name, band, has_position) in enumerate(photos):
            p = ODM_Photo.__new__(ODM_Photo)
            p.filename, p.band_name, p.band_index, p.capture_uuid = name, band, 0, str(i)
            p.latitude, p.longitude = (45.0, 9.0) if has_position else (None, None)
            p.camera_make, p.camera_model = "", ""
            objects.append(p)
        windll = mock.Mock()
        windll.kernel32.GetACP.return_value = 1252
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(ctypes, "windll", windll, create=True), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                dataset.check_photo_names(objects, self.args(*options))
            except system.ExitException:
                return True
        return False

    def test_redundant_band_stops_nothing(self):
        bands = [(band + ".jpg", band, True) for band in ("Red", "Green", "Blue")]
        self.assertFalse(self.check(bands + [("é.jpg", "RGB", True)]))
        self.assertTrue(self.check(bands + [("é.jpg", "NIR", True)]))

    def test_split_job_counts_only_photos_with_a_position(self):
        photos = [("%s.jpg" % i, "RGB", True) for i in range(19)]
        for has_position in (False, True):
            job = photos + [("é.jpg", "RGB", has_position)]
            self.assertEqual(self.check(job, "--split", "10"), has_position)
            self.assertTrue(self.check(job))
            # The split stage runs all stages on the submodels
            self.assertEqual(self.check(job, "--split", "10", "--end-with", "merge"), has_position)
            self.assertFalse(self.check(job, "--split", "10", "--end-with", "dataset"))

    def test_video_name_stops_before_frames_are_made(self):
        import cv2
        import numpy as np

        video = os.path.join(self.tmp, "video.mp4")
        writer = cv2.VideoWriter(video, cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
        for i in range(5):
            writer.write(np.full((48, 64, 3), i * 40, dtype=np.uint8))
        writer.release()
        os.rename(video, os.path.join(self.images, "vidéo.mp4"))
        self.add("plain.jpg")
        with mock.patch.object(dataset, "extract_subtitles", side_effect=AssertionError("read the video")):
            self.assert_stops(names="Cannot use 1 of the videos: vidéo.mp4")
        self.assertEqual(sorted(os.listdir(self.images)), ["plain.jpg", "vidéo.mp4"])

    def test_unusable_video_names_stop_nothing_until_a_valid_video_is_present(self):
        import cv2
        import numpy as np

        self.add("plain.jpg")
        header = b"\x00\x00\x00\x18ftypisom"
        unopenable = os.path.join(self.images, "unopenable_é.mp4")
        zero_fps = os.path.join(self.images, "zerofps_é.mp4")
        empty = os.path.join(self.images, "empty_é.mp4")
        for path in (unopenable, zero_fps, empty):
            with open(path, "wb") as f:
                f.write(header)

        real_capture = cv2.VideoCapture

        def fake_capture(path):
            if path in (unopenable, zero_fps, empty):
                cap = mock.Mock()
                if path == unopenable:
                    cap.isOpened.return_value = False
                elif path == zero_fps:
                    cap.isOpened.return_value = True
                    cap.get.side_effect = lambda prop: 5 if prop == cv2.CAP_PROP_FRAME_COUNT else 0.0
                else:
                    cap.isOpened.return_value = True
                    cap.get.side_effect = lambda prop: 0 if prop == cv2.CAP_PROP_FRAME_COUNT else 10.0
                return cap
            return real_capture(path)

        with mock.patch("modules.video.video2dataset.cv2.VideoCapture", side_effect=fake_capture), \
                mock.patch.object(dataset, "extract_subtitles"):
            self.assertEqual(self.run_stage(), ["plain.jpg"])

            valid = os.path.join(self.tmp, "valid.mp4")
            writer = cv2.VideoWriter(valid, cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
            for i in range(5):
                writer.write(np.full((48, 64, 3), i * 40, dtype=np.uint8))
            writer.release()
            os.rename(valid, os.path.join(self.images, "valid_é.mp4"))

            self.assert_stops("--rerun-all", names="Cannot use 1 of the videos: valid_é.mp4")


if __name__ == "__main__":
    unittest.main()
