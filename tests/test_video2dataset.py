import collections
import contextlib
import datetime
import hashlib
import io
from math import ceil
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

import cv2
import numpy as np
from PIL import Image

from modules.video import video2dataset
from modules.video.video2dataset import (
    FFMPEG_DOWNLOADS,
    ISO_BMFF_BOX_TYPES,
    VIDEO_FORMAT_WHITELIST,
    Video2Dataset,
    check_video_container,
    extract_subtitles,
    get_ffmpeg,
    get_video_info,
    limit_files,
)

WIDTH, HEIGHT = 160, 120
MTIME = 1700000000


def write_video(path, frames, fps, seed, black=(), repeat=(), fourcc="mp4v"):
    """Write a small video whose frames change all the time.
    black: range of frame numbers that are all black.
    repeat: range of frame numbers that repeat the frame before the range."""
    rng = np.random.default_rng(seed)
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*fourcc), fps, (WIDTH, HEIGHT))
    assert writer.isOpened()
    last = None
    for i in range(frames):
        if i in black:
            frame = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
        elif i in repeat and last is not None:
            frame = last
        else:
            grid = rng.integers(0, 256, (12, 16, 3)).astype(np.uint8)
            frame = cv2.resize(grid, (WIDTH, HEIGHT), interpolation=cv2.INTER_CUBIC)
            noise = rng.integers(0, 30, (HEIGHT, WIDTH, 3)).astype(np.uint8)
            frame = cv2.add(frame, noise)
            last = frame
        writer.write(frame)
    writer.release()
    os.utime(path, (MTIME, MTIME))


def write_srt(path, frames, fps):
    """One row per frame, in the DJI Mavic Mini format"""
    def stamp(seconds):
        ms = int(round(seconds * 1000))
        return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)

    with open(path, "w") as f:
        for i in range(frames):
            f.write("%d\n" % (i + 1))
            f.write("%s --> %s\n" % (stamp(i / fps), stamp((i + 1) / fps)))
            f.write("F/2.8, SS 206.14, ISO 150, EV 0, GPS (%.6f, %.6f, %.1f), D 2.80m\n\n" % (
                11.0 + i * 0.0001, 45.0 + i * 0.00005, 30.0 + i * 0.1))


class Counts:
    """How often the expensive steps ran"""
    def __init__(self):
        self.encodes = 0
        self.saves = 0
        self.captures = 0


@contextlib.contextmanager
def counting(counts, fail_encode_after=None, fail_save_after=None):
    """Count cv2.imencode, PIL saves and VideoCapture constructions.
    Can raise from the nth encode or the nth PIL save to simulate a crash."""
    imencode = cv2.imencode
    capture = cv2.VideoCapture
    save = Image.Image.save

    def counting_imencode(*args, **kwargs):
        counts.encodes += 1
        if fail_encode_after is not None and counts.encodes > fail_encode_after:
            raise RuntimeError("encode failed")
        return imencode(*args, **kwargs)

    def counting_capture(*args, **kwargs):
        counts.captures += 1
        return capture(*args, **kwargs)

    def counting_save(self, *args, **kwargs):
        counts.saves += 1
        if fail_save_after is not None and counts.saves > fail_save_after:
            raise RuntimeError("save failed")
        return save(self, *args, **kwargs)

    with mock.patch("modules.video.video2dataset.cv2.imencode", side_effect=counting_imencode), \
         mock.patch("modules.video.video2dataset.cv2.VideoCapture", side_effect=counting_capture), \
         mock.patch.object(Image.Image, "save", counting_save):
        yield


def run(inputs, output, limit, **failures):
    """Run Video2Dataset quietly. Returns the file list and the counts."""
    v2d = Video2Dataset(input=inputs, output=output, limit=limit)
    counts = Counts()
    with counting(counts, **failures):
        with contextlib.redirect_stdout(io.StringIO()):
            paths = v2d.ProcessVideo()
    return paths, counts


def read_dir(path):
    result = {}
    for name in os.listdir(path):
        with open(os.path.join(path, name), "rb") as f:
            result[name] = f.read()
    return result


def expected_names(names, limit):
    """What limit_files keeps, computed on names only"""
    if len(names) <= limit:
        return list(names)
    return [names[i] for i in np.linspace(0, len(names) - 1, limit, dtype=int)]


class TestVideo2Dataset(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = cls.tmp.name
        cls.video_a = os.path.join(root, "a.mp4")
        cls.video_b = os.path.join(root, "b.mp4")
        write_video(cls.video_a, 240, 10, seed=1, black=range(50, 58), repeat=range(100, 106))
        write_video(cls.video_b, 180, 12, seed=2, black=range(30, 36), repeat=range(90, 99))
        write_srt(os.path.join(root, "a.srt"), 240, 10)

        # Reference: no limit, every selected frame is saved
        cls.ref_dir = os.path.join(root, "ref_one")
        cls.ref_paths, cls.ref_counts = run([cls.video_a], cls.ref_dir, None)
        cls.ref_dir2 = os.path.join(root, "ref_two")
        cls.ref_paths2, cls.ref_counts2 = run([cls.video_a, cls.video_b], cls.ref_dir2, None)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def out(self, name):
        return os.path.join(self.tmp.name, name)

    def check_limited(self, inputs, ref_dir, ref_paths, limit, name):
        n = len(ref_paths)
        ref_names = [os.path.basename(p) for p in ref_paths]
        want = expected_names(ref_names, limit)

        paths, counts = run(inputs, self.out(name), limit)

        self.assertEqual([os.path.basename(p) for p in paths], want)
        self.assertTrue(all(type(p) is str for p in paths))
        self.assertTrue(all(os.path.dirname(p) == self.out(name) for p in paths))

        files = read_dir(self.out(name))
        self.assertEqual(sorted(files), sorted(want))
        ref_files = read_dir(ref_dir)
        for file_name in want:
            self.assertEqual(files[file_name], ref_files[file_name], file_name)
        return n, counts

    def test_reference_has_enough_frames(self):
        self.assertGreater(len(self.ref_paths), 60)
        self.assertGreater(len(self.ref_paths2), len(self.ref_paths) + 30)
        self.assertEqual(self.ref_counts.saves, len(self.ref_paths))
        self.assertEqual(self.ref_counts2.saves, len(self.ref_paths2))
        # Black and repeated frames are not selected
        self.assertLess(len(self.ref_paths), 120)

    def test_limit_one_video(self):
        n = len(self.ref_paths)
        self.check_limited([self.video_a], self.ref_dir, self.ref_paths, n // 4, "one")

    def test_limit_two_videos(self):
        n = len(self.ref_paths2)
        self.check_limited([self.video_a, self.video_b], self.ref_dir2, self.ref_paths2, n // 4, "two")

    def test_limit_of_one(self):
        self.check_limited([self.video_a, self.video_b], self.ref_dir2, self.ref_paths2, 1, "single")

    def test_limit_encodes_every_frame_but_saves_only_kept_ones(self):
        n = len(self.ref_paths2)
        limit = n // 4
        _, counts = self.check_limited([self.video_a, self.video_b], self.ref_dir2, self.ref_paths2, limit, "early")
        self.assertEqual(counts.encodes, n)
        self.assertEqual(counts.saves, limit)
        # One capture per video for the info and one for the frames, no second pass
        self.assertEqual(counts.captures, self.ref_counts2.captures)
        self.assertEqual(counts.captures, 4)

    def test_without_limit_every_frame_is_encoded_and_saved(self):
        n = len(self.ref_paths2)
        self.assertEqual(self.ref_counts2.encodes, n)
        self.assertEqual(self.ref_counts2.saves, n)

    def test_limit_equal_to_frame_count(self):
        n = len(self.ref_paths)
        paths, counts = run([self.video_a], self.out("equal"), n)
        self.assertEqual([os.path.basename(p) for p in paths], [os.path.basename(p) for p in self.ref_paths])
        self.assertTrue(all(type(p) is str for p in paths))
        self.assertEqual(read_dir(self.out("equal")), read_dir(self.ref_dir))
        self.assertEqual(counts.saves, n)

    def test_limit_above_frame_count(self):
        n = len(self.ref_paths2)
        paths, counts = run([self.video_a, self.video_b], self.out("above"), n + 50)
        self.assertEqual([os.path.basename(p) for p in paths], [os.path.basename(p) for p in self.ref_paths2])
        self.assertEqual(read_dir(self.out("above")), read_dir(self.ref_dir2))
        self.assertEqual(counts.saves, n)

    def test_stale_file_of_a_dropped_frame_is_removed(self):
        n = len(self.ref_paths)
        names = [os.path.basename(p) for p in self.ref_paths]
        want = expected_names(names, n // 4)
        dropped = [name for name in names if name not in want][0]
        out = self.out("stale")
        os.makedirs(out)
        with open(os.path.join(out, dropped), "wb") as f:
            f.write(b"old")
        run([self.video_a], out, n // 4)
        self.assertEqual(sorted(os.listdir(out)), sorted(want))

    def project(self, name):
        """A fresh project folder with an images/ output folder inside it"""
        parent = self.out(name)
        os.makedirs(parent)
        return parent, os.path.join(parent, "images")

    def test_temp_folder_is_removed_after_success(self):
        n = len(self.ref_paths)
        parent, images = self.project("clean")
        want = expected_names([os.path.basename(p) for p in self.ref_paths], n // 4)
        run([self.video_a], images, n // 4)
        self.assertEqual(sorted(os.listdir(images)), sorted(want))
        self.assertEqual(os.listdir(parent), ["images"])

    def test_temp_folder_is_next_to_the_output_folder_while_running(self):
        parent, images = self.project("spy")
        seen = []
        imencode = cv2.imencode

        def spying_imencode(*args, **kwargs):
            seen.append((sorted(os.listdir(parent)), os.listdir(images)))
            return imencode(*args, **kwargs)

        with mock.patch("modules.video.video2dataset.cv2.imencode", side_effect=spying_imencode):
            run([self.video_a], images, 10)
        self.assertTrue(seen)
        for in_parent, in_images in seen:
            self.assertEqual(len(in_parent), 2)
            self.assertTrue(in_parent[0].startswith(".video-frames-"))
            self.assertEqual(in_parent[1], "images")
            self.assertEqual(in_images, [])

    def test_output_folder_given_with_a_trailing_slash(self):
        parent, images = self.project("slash")
        run([self.video_a], images + os.sep, 10)
        self.assertEqual(len(os.listdir(images)), 10)
        self.assertEqual(os.listdir(parent), ["images"])

    def check_cleaned_after_failure(self, name, **failures):
        parent, images = self.project(name)
        with self.assertRaises(RuntimeError):
            run([self.video_a], images, 10, **failures)
        # Only final frames written before the error remain in images/,
        # and the temporary folder next to it is gone
        names = set(os.path.basename(p) for p in self.ref_paths)
        for entry in os.listdir(images):
            self.assertIn(entry, names)
            self.assertTrue(os.path.isfile(os.path.join(images, entry)))
        self.assertEqual(os.listdir(parent), ["images"])
        return os.listdir(images)

    def test_temp_folder_is_removed_after_failure_while_reading(self):
        left = self.check_cleaned_after_failure("fail_read", fail_encode_after=20)
        self.assertEqual(left, [])

    def test_temp_folder_is_removed_after_failure_while_writing(self):
        left = self.check_cleaned_after_failure("fail_write", fail_save_after=3)
        self.assertEqual(len(left), 3)

    def test_limit_zero_means_no_limit(self):
        paths, counts = run([self.video_a], self.out("zero"), 0)
        self.assertEqual(len(paths), len(self.ref_paths))
        self.assertEqual(read_dir(self.out("zero")), read_dir(self.ref_dir))

    def test_limit_files_is_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for i in range(10):
                p = os.path.join(d, "f%d.jpg" % i)
                with open(p, "wb") as f:
                    f.write(b"x")
                paths.append(p)
            kept = limit_files(paths, 4)
            self.assertEqual([os.path.basename(p) for p in kept], ["f0.jpg", "f3.jpg", "f6.jpg", "f9.jpg"])
            self.assertEqual(sorted(os.listdir(d)), ["f0.jpg", "f3.jpg", "f6.jpg", "f9.jpg"])


class TestVideoContainerCheck(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def write(self, name, data):
        path = os.path.join(self.root, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_accepts_iso_bmff_headers_and_case_variants(self):
        for ext in (".mp4", ".mov", ".lrv", ".MP4", ".MOV", ".LRV"):
            for box in ISO_BMFF_BOX_TYPES:
                with self.subTest(ext=ext, box=box):
                    path = self.write("clip_" + box.decode() + ext, b"\x00\x00\x00\x18" + box)
                    self.assertTrue(check_video_container(path))

    def test_accepts_mpegts_packet_layouts(self):
        # Standard 188-byte packet layout
        ts_188 = b"\x47" + b"\x00" * 187 + b"\x47"
        # 192-byte M2TS/BDAV layout: 4-byte timestamp before each 188-byte packet
        ts_192 = (b"\x00\x00\x00\x01" + b"\x47" + b"\x00" * 187) * 2 + b"\x00\x00\x00\x02\x47"
        # 204-byte FEC layout: 188-byte packet followed by 16 trailing bytes
        ts_204 = (b"\x47" + b"\x00" * 203) * 2 + b"\x47"
        # Unaligned captures: cut mid-packet, leading bytes, and stray 0x47 before sync
        ts_cut = (b"\x47" + b"\x00" * 187) * 4
        ts_cut = ts_cut[100:]
        ts_lead = b"\x00" * 300 + (b"\x47" + b"\x00" * 187) * 3
        ts_payload_sync = b"\x00" * 10 + b"\x47" + b"\x00" * 20 + (b"\x47" + b"\x00" * 187) * 3
        ts_cut_192 = ((b"\x00\x00\x00\x01\x47" + b"\x00" * 187) * 4)[50:]
        for ext in (".ts", ".TS"):
            for label, data in (
                ("188", ts_188),
                ("192", ts_192),
                ("204", ts_204),
                ("cut", ts_cut),
                ("lead", ts_lead),
                ("payload_sync", ts_payload_sync),
                ("cut_192", ts_cut_192),
            ):
                with self.subTest(ext=ext, layout=label):
                    path = self.write("clip_" + label + ext, data)
                    self.assertTrue(check_video_container(path))

    def test_rejects_mismatched_short_and_unsupported_files(self):
        cases = (
            ("text.mp4", b"plain text content"),
            ("text.mov", b"plain text content"),
            ("text.lrv", b"plain text content"),
            ("text.MP4", b"<?xml version='1.0'?><root/>"),
            ("text.ts", b"plain text content" * 20),
            ("short.mp4", b"\x00\x00\x00\x18fty"),
            ("short.ts", b"\x47" + b"\x00" * 187),
            ("nosync.ts", b"\x47" + b"\x00" * 200),
            ("bad_m2ts.ts", (b"\x00\x00\x00\x01\x47" + b"\x00" * 187) * 2 + b"\x00\x00\x00\x02\x00"),
            ("bad_fec.ts", (b"\x47" + b"\x00" * 203) * 2 + b"\x00"),
            ("unknown_box.mp4", b"\x00\x00\x00\x18zzzz"),
            ("other.avi", b"\x00\x00\x00\x18ftyp"),
            ("other.txt", b"\x00\x00\x00\x18ftyp"),
        )
        for name, data in cases:
            with self.subTest(name=name):
                path = self.write(name, data)
                self.assertFalse(check_video_container(path))
        self.assertFalse(check_video_container(os.path.join(self.root, "missing.mp4")))

    def test_get_video_info_rejects_mismatched_container(self):
        for name in ("bad.mp4", "bad.mov", "bad.lrv", "bad.ts"):
            with self.subTest(name=name):
                path = self.write(name, b"not a video")
                with mock.patch("modules.video.video2dataset.cv2.VideoCapture") as capture:
                    with self.assertRaises(ValueError) as raised:
                        get_video_info(path)
                self.assertIn(name, str(raised.exception))
                capture.assert_not_called()

    def test_extract_subtitles_skips_mismatched_container(self):
        for name in ("bad.mp4", "bad.mov", "bad.lrv", "bad.ts"):
            with self.subTest(name=name):
                path = self.write(name, b"not a video")
                with mock.patch("modules.video.video2dataset.get_ffmpeg") as get_ffmpeg, \
                     mock.patch("modules.video.video2dataset.system.run") as run_cmd, \
                     mock.patch("modules.video.video2dataset.log.WARNING") as warn:
                    extract_subtitles(path)
                get_ffmpeg.assert_not_called()
                run_cmd.assert_not_called()
                warn.assert_called_once()
                self.assertIn(name, warn.call_args[0][0])

    def test_extract_subtitles_sets_format_whitelist_before_input(self):
        video = self.write("clip.mp4", b"\x00\x00\x00\x18ftypisom")
        srt = os.path.join(self.root, "clip.srt")
        with mock.patch("modules.video.video2dataset.get_ffmpeg", return_value="/bin/ffmpeg"), \
             mock.patch("modules.video.video2dataset.system.run") as run_cmd:
            extract_subtitles(video)
        run_cmd.assert_called_once_with([
            "/bin/ffmpeg",
            "-format_whitelist", VIDEO_FORMAT_WHITELIST,
            "-i", video,
            "-map", "0:s:0",
            "-f", "srt", srt + ".tmp",
            "-y", "-hide_banner", "-loglevel", "panic",
        ])

    def test_get_video_info_rejects_unopenable_video(self):
        path = self.write("unopenable.mp4", b"\x00\x00\x00\x18ftypisom")
        cap = mock.Mock()
        cap.isOpened.return_value = False
        with mock.patch("modules.video.video2dataset.cv2.VideoCapture", return_value=cap):
            with self.assertRaises(ValueError) as raised:
                get_video_info(path)
        self.assertIn("unopenable.mp4", str(raised.exception))
        cap.release.assert_called_once()

    def test_process_video_skips_mismatched_file_and_keeps_valid_video(self):
        bad = self.write("bad.mp4", b"not a video")
        good = os.path.join(self.root, "good.mp4")
        write_video(good, 40, 10, seed=7)
        out_mixed = os.path.join(self.root, "frames_mixed")
        out_ref = os.path.join(self.root, "frames_ref")
        ref_paths, _ = run([good], out_ref, None)
        seen = []
        real_capture = cv2.VideoCapture

        def spy_capture(path):
            seen.append(path)
            return real_capture(path)

        with mock.patch("modules.video.video2dataset.cv2.VideoCapture", side_effect=spy_capture), \
             mock.patch("modules.video.video2dataset.log.WARNING") as warn, \
             contextlib.redirect_stdout(io.StringIO()):
            paths = Video2Dataset(input=[bad, good], output=out_mixed).ProcessVideo()

        self.assertEqual([os.path.basename(p) for p in paths], [os.path.basename(p) for p in ref_paths])
        self.assertEqual(read_dir(out_mixed), read_dir(out_ref))
        self.assertEqual(seen, [good, good])
        warn.assert_called_once()
        self.assertIn("bad.mp4", warn.call_args[0][0])

    def test_process_video_continues_when_capture_fails_to_open(self):
        good_a = os.path.join(self.root, "good_a.mp4")
        good_b = os.path.join(self.root, "good_b.mp4")
        unopenable = self.write("unopenable.mp4", b"\x00\x00\x00\x18ftypisom")
        write_video(good_a, 40, 10, seed=9)
        write_video(good_b, 40, 10, seed=10)
        real_capture = cv2.VideoCapture

        for label, is_opened in (("unopenable", False), ("zero_fps", True)):
            with self.subTest(case=label):
                out = os.path.join(self.root, "frames_" + label)

                def fake_capture(path, is_opened=is_opened):
                    if path == unopenable:
                        cap = mock.Mock()
                        cap.get.return_value = 0
                        cap.isOpened.return_value = is_opened
                        return cap
                    return real_capture(path)

                with mock.patch("modules.video.video2dataset.cv2.VideoCapture", side_effect=fake_capture), \
                     mock.patch("modules.video.video2dataset.log.WARNING") as warn, \
                     contextlib.redirect_stdout(io.StringIO()):
                    paths = Video2Dataset(input=[good_a, unopenable, good_b], output=out).ProcessVideo()

                names = [os.path.basename(p) for p in paths]
                self.assertTrue(any(n.startswith("good_a_") for n in names), names)
                self.assertTrue(any(n.startswith("good_b_") for n in names), names)
                warn.assert_called_once()
                self.assertIn("unopenable.mp4", warn.call_args[0][0])

    def _extract_frames_directly(self, video_path, output_dir):
        """Read video_path with plain cv2.VideoCapture and save frames with the same selection."""
        os.makedirs(output_dir, exist_ok=True)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENCV_FFMPEG_CAPTURE_OPTIONS", None)
            cap = cv2.VideoCapture(video_path)
        self.assertTrue(cap.isOpened())
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        frame_rate = cap.get(cv2.CAP_PROP_FPS)
        basename = os.path.splitext(os.path.basename(video_path))[0]
        video_info = collections.namedtuple("VideoInfo", ["total_frames", "frame_rate", "basename"])(
            total_frames, frame_rate, basename
        )
        ref = Video2Dataset(input=[video_path], output=output_dir, use_loc_parsers=False)
        ref.limited = False
        ref.temp_dir = None
        ref.pending = []
        ref.global_idx = 0
        ref.date_now = datetime.datetime.fromtimestamp(os.path.getmtime(video_path))
        ref.frames_memory = []
        window_size = max(round(frame_rate / 4.0), 1)
        window = []
        paths = []
        while cap.isOpened():
            ret, frame = cap.read()
            if not ret:
                break
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            h, w = gray.shape
            res = ref.internal_resolution
            if res < w or res < h:
                factor = res / max(w, h)
                gray = cv2.resize(gray, (int(ceil(w * factor)), int(ceil(h * factor))), interpolation=cv2.INTER_AREA)
            window.append((ref.frame_index, ref.CalculateSharpness(gray), frame, gray))
            ref.frame_index += 1
            if len(window) >= window_size:
                paths.extend(ref.ProcessFrame(window, video_info, None))
                window = []
        if window:
            paths.extend(ref.ProcessFrame(window, video_info, None))
        cap.release()
        return paths

    def test_ordinary_video_frames_match_direct_capture(self):
        src_mp4 = os.path.join(self.root, "src.mp4")
        src_mov = os.path.join(self.root, "src.mov")
        src_ts = os.path.join(self.root, "src.ts")
        cut_ts = os.path.join(self.root, "src_cut.ts")
        lead_ts = os.path.join(self.root, "src_lead.ts")
        write_video(src_mp4, 40, 10, seed=13)
        write_video(src_mov, 40, 10, seed=14)
        write_video(src_ts, 40, 10, seed=15, fourcc="mp2v")
        with open(src_ts, "rb") as f:
            ts_bytes = f.read()
        with open(cut_ts, "wb") as f:
            f.write(ts_bytes[100:])
        with open(lead_ts, "wb") as f:
            f.write(b"\x00" * 300 + ts_bytes)
        variants = (
            ("clip.mp4", src_mp4),
            ("clip.MP4", src_mp4),
            ("clip.lrv", src_mp4),
            ("clip.LRV", src_mp4),
            ("clip.mov", src_mov),
            ("clip.MOV", src_mov),
            ("clip.ts", src_ts),
            ("clip.TS", src_ts),
            ("cut.ts", cut_ts),
            ("lead.ts", lead_ts),
        )
        for name, src in variants:
            with self.subTest(name=name):
                path = os.path.join(self.root, name)
                shutil.copy2(src, path)
                os.utime(path, (MTIME, MTIME))
                out_checked = os.path.join(self.root, "checked_" + name.replace(".", "_"))
                out_direct = os.path.join(self.root, "direct_" + name.replace(".", "_"))
                ref_paths = self._extract_frames_directly(path, out_direct)
                with contextlib.redirect_stdout(io.StringIO()):
                    got_paths = Video2Dataset(input=[path], output=out_checked, use_loc_parsers=False).ProcessVideo()
                self.assertTrue(got_paths)
                self.assertEqual([os.path.basename(p) for p in got_paths], [os.path.basename(p) for p in ref_paths])
                self.assertEqual(read_dir(out_checked), read_dir(out_direct))

    def test_extract_subtitles_matches_direct_ffmpeg(self):
        fake_module = os.path.join(self.root, "modules", "video", "video2dataset.py")
        real_download = video2dataset.download
        download_error = []

        def tracked_download(*args, **kwargs):
            try:
                return real_download(*args, **kwargs)
            except Exception as exc:
                download_error.append(exc)
                raise

        with mock.patch("modules.video.video2dataset.__file__", fake_module), \
             mock.patch("modules.video.video2dataset.download", side_effect=tracked_download):
            ffmpeg_bin = get_ffmpeg()
        if ffmpeg_bin is None:
            if download_error:
                self.skipTest("FFmpeg download failed: %s" % download_error[0])
            self.fail("get_ffmpeg failed after download")

        src_mp4 = os.path.join(self.root, "sub_src.mp4")
        src_mov = os.path.join(self.root, "sub_src.mov")
        write_video(src_mp4, 20, 10, seed=16)
        write_video(src_mov, 20, 10, seed=17)
        srt_in = os.path.join(self.root, "input.srt")
        with open(srt_in, "w", encoding="utf-8") as f:
            f.write(
                "1\n00:00:00,000 --> 00:00:01,000\nFrame one café\n\n"
                "2\n00:00:01,000 --> 00:00:02,000\nFrame two\n"
            )
        muxed_mp4 = os.path.join(self.root, "muxed.mp4")
        muxed_mov = os.path.join(self.root, "muxed.mov")
        muxed_lrv = os.path.join(self.root, "muxed.lrv")
        subprocess.run(
            [ffmpeg_bin, "-v", "error", "-y", "-i", src_mp4, "-i", srt_in, "-c:v", "copy", "-c:s", "mov_text", muxed_mp4],
            check=True,
        )
        subprocess.run(
            [ffmpeg_bin, "-v", "error", "-y", "-i", src_mov, "-i", srt_in, "-c:v", "copy", "-c:s", "mov_text", muxed_mov],
            check=True,
        )
        subprocess.run(
            [ffmpeg_bin, "-v", "error", "-y", "-i", src_mp4, "-i", srt_in, "-c:v", "copy", "-c:s", "mov_text", "-f", "mp4", muxed_lrv],
            check=True,
        )

        cases = (
            ("real.mp4", muxed_mp4),
            ("real.MP4", muxed_mp4),
            ("real.mov", muxed_mov),
            ("real.MOV", muxed_mov),
            ("real.lrv", muxed_lrv),
            ("real.LRV", muxed_lrv),
        )
        for name, src in cases:
            with self.subTest(name=name):
                case_dir = os.path.join(self.root, "real_sub_" + name.replace(".", "_"))
                os.makedirs(case_dir, exist_ok=True)
                video = os.path.join(case_dir, name)
                shutil.copy2(src, video)
                direct_srt = os.path.join(case_dir, "direct.srt")
                subprocess.run(
                    [ffmpeg_bin, "-i", video, "-map", "0:s:0", "-f", "srt", direct_srt, "-y", "-hide_banner", "-loglevel", "panic"],
                    check=True,
                )
                with open(direct_srt, "rb") as f:
                    expected_bytes = f.read()
                self.assertIn(b"Frame one caf", expected_bytes)

                with mock.patch("modules.video.video2dataset.__file__", fake_module):
                    extract_subtitles(video, overwrite=True)
                got_srt = os.path.join(case_dir, os.path.splitext(name)[0] + ".srt")
                with open(got_srt, "rb") as f:
                    got_bytes = f.read()
                self.assertEqual(got_bytes, expected_bytes)
                self.assertFalse(os.path.exists(got_srt + ".tmp"))

    @unittest.skipIf(sys.platform == "win32", "uses a POSIX stand-in executable")
    def test_extract_subtitles_preserves_bytes_for_supported_containers(self):
        expected_srt = (
            "1\n00:00:00,000 --> 00:00:01,000\nFrame one café\n\n"
            "2\n00:00:01,000 --> 00:00:02,000\nFrame two\n"
        ).encode("utf-8")
        fixture_path = self.write("expected.srt", expected_srt)
        script = os.path.join(self.root, "ffmpeg")
        with open(script, "w", encoding="utf-8") as f:
            f.write(
                "#!%s\n"
                "import shutil, sys\n"
                "assert sys.argv[1:3] == ['-format_whitelist', %r]\n"
                "assert sys.argv[3] == '-i'\n"
                "shutil.copyfile(%r, sys.argv[sys.argv.index('-f') + 2])\n"
                % (sys.executable, VIDEO_FORMAT_WHITELIST, fixture_path)
            )
        os.chmod(script, 0o755)
        ts_cut = ((b"\x47" + b"\x00" * 187) * 4)[100:]
        cases = (
            ("sub.mp4", b"\x00\x00\x00\x18ftypisom"),
            ("sub.MP4", b"\x00\x00\x00\x18ftypisom"),
            ("sub.mov", b"\x00\x00\x00\x14ftypqt  "),
            ("sub.MOV", b"\x00\x00\x00\x14ftypqt  "),
            ("sub.lrv", b"\x00\x00\x00\x18ftypisom"),
            ("sub.ts", (b"\x47" + b"\x00" * 187) * 3),
            ("cut.TS", ts_cut),
        )
        for name, header in cases:
            with self.subTest(name=name):
                sub_dir = os.path.join(self.root, "sub_" + name.replace(".", "_"))
                os.makedirs(sub_dir, exist_ok=True)
                video = os.path.join(sub_dir, name)
                with open(video, "wb") as f:
                    f.write(header)
                with mock.patch("modules.video.video2dataset.get_ffmpeg", return_value=script):
                    extract_subtitles(video, overwrite=True)
                srt = os.path.join(sub_dir, os.path.splitext(name)[0] + ".srt")
                self.assertEqual(sorted(os.listdir(sub_dir)), sorted([name, os.path.basename(srt)]))
                with open(srt, "rb") as f:
                    self.assertEqual(f.read(), expected_srt)

    def test_opencv_capture_options_set_and_restored(self):
        good = os.path.join(self.root, "good.mp4")
        write_video(good, 20, 10, seed=11)
        out = os.path.join(self.root, "frames")
        expected = "format_whitelist;" + VIDEO_FORMAT_WHITELIST
        real_capture = cv2.VideoCapture

        for initial in (None, "rtsp_transport;tcp"):
            with self.subTest(initial=initial):
                env_patch = {} if initial is None else {"OPENCV_FFMPEG_CAPTURE_OPTIONS": initial}
                with mock.patch.dict(os.environ, env_patch, clear=False):
                    if initial is None:
                        os.environ.pop("OPENCV_FFMPEG_CAPTURE_OPTIONS", None)

                    seen = []

                    def spy_capture(path):
                        seen.append(os.environ.get("OPENCV_FFMPEG_CAPTURE_OPTIONS"))
                        return real_capture(path)

                    with mock.patch("modules.video.video2dataset.cv2.VideoCapture", side_effect=spy_capture), \
                         contextlib.redirect_stdout(io.StringIO()):
                        Video2Dataset(input=[good], output=out).ProcessVideo()

                    self.assertEqual(seen, [expected, expected])
                    self.assertEqual(os.environ.get("OPENCV_FFMPEG_CAPTURE_OPTIONS"), initial)

        # Also restored when VideoCapture raises
        with mock.patch.dict(os.environ, {"OPENCV_FFMPEG_CAPTURE_OPTIONS": "custom;1"}, clear=False):
            with mock.patch("modules.video.video2dataset.cv2.VideoCapture", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    get_video_info(good)
            self.assertEqual(os.environ.get("OPENCV_FFMPEG_CAPTURE_OPTIONS"), "custom;1")


class TestGetFfmpegChecksum(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.fake_module = os.path.join(self.root, "modules", "video", "video2dataset.py")
        self.base_dir = os.path.join(self.root, "storage", "binaries")

    def make_zip(self, data, name="ffmpeg"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr(name, data)
        return buf.getvalue()

    def test_unpinned_version_returns_none_without_download(self):
        with mock.patch("modules.video.video2dataset.__file__", self.fake_module), \
             mock.patch("modules.video.video2dataset.download") as dl, \
             mock.patch("modules.video.video2dataset.log.WARNING") as warn:
            result = get_ffmpeg(version="9.9.9")
        self.assertIsNone(result)
        dl.assert_not_called()
        warn.assert_called_once()

    def test_returns_existing_cached_binary_without_download(self):
        os.makedirs(self.base_dir, exist_ok=True)
        cached = os.path.join(self.base_dir, "ffmpeg")
        with open(cached, "wb") as f:
            f.write(b"cached")
        with mock.patch("modules.video.video2dataset.__file__", self.fake_module), \
             mock.patch("modules.video.video2dataset.sys.platform", "linux"), \
             mock.patch("modules.video.video2dataset.download") as dl:
            result = get_ffmpeg()
        self.assertEqual(result, cached)
        dl.assert_not_called()

    def test_rejects_mismatched_sha256_without_extracting(self):
        payload = self.make_zip(b"unexpected-binary")
        actual = hashlib.sha256(payload).hexdigest()

        def fake_download(url, dest, progress_callback=None):
            part_path = os.path.join(dest, "ffmpeg.zip.part0")
            with open(part_path, "wb") as f:
                f.write(b"partial")
            zip_path = os.path.join(dest, "ffmpeg.zip")
            with open(zip_path, "wb") as f:
                f.write(payload)
            return zip_path

        with mock.patch("modules.video.video2dataset.__file__", self.fake_module), \
             mock.patch("modules.video.video2dataset.sys.platform", "linux"), \
             mock.patch("modules.video.video2dataset.platform.machine", return_value="x86_64"), \
             mock.patch("modules.video.video2dataset.download", side_effect=fake_download), \
             mock.patch("modules.video.video2dataset.zipfile.ZipFile") as zf, \
             mock.patch("modules.video.video2dataset.log.WARNING") as warn:
            result = get_ffmpeg()

        self.assertIsNone(result)
        zf.assert_not_called()
        warn.assert_called_once()
        expected = FFMPEG_DOWNLOADS[("7.0.2", "amd64")][1]
        self.assertIn(expected, warn.call_args[0][0])
        self.assertIn(actual, warn.call_args[0][0])
        self.assertEqual(os.listdir(self.base_dir), [])

    def test_extracts_verified_archive_and_cleans_temp_dir(self):
        payload = self.make_zip(b"verified-ffmpeg")
        digest = hashlib.sha256(payload).hexdigest()
        url = "https://example.com/ffmpeg-7.0.2-amd64.zip"

        def fake_download(dl_url, dest, progress_callback=None):
            self.assertEqual(dl_url, url)
            zip_path = os.path.join(dest, "ffmpeg.zip")
            with open(zip_path, "wb") as f:
                f.write(payload)
            return zip_path

        pins = {("7.0.2", "amd64"): (url, digest)}
        with mock.patch("modules.video.video2dataset.__file__", self.fake_module), \
             mock.patch("modules.video.video2dataset.sys.platform", "linux"), \
             mock.patch("modules.video.video2dataset.platform.machine", return_value="x86_64"), \
             mock.patch.dict(FFMPEG_DOWNLOADS, pins, clear=True), \
             mock.patch("modules.video.video2dataset.download", side_effect=fake_download):
            result = get_ffmpeg()

        expected_path = os.path.join(self.base_dir, "ffmpeg")
        self.assertEqual(result, expected_path)
        self.assertEqual(os.listdir(self.base_dir), ["ffmpeg"])
        with open(expected_path, "rb") as f:
            self.assertEqual(f.read(), b"verified-ffmpeg")
        if os.name != "nt":
            self.assertTrue(os.access(expected_path, os.X_OK))

    def test_aarch64_uses_arm64_pin(self):
        seen_urls = []

        def fake_download(url, dest, progress_callback=None):
            seen_urls.append(url)
            raise RuntimeError("stop")

        with mock.patch("modules.video.video2dataset.__file__", self.fake_module), \
             mock.patch("modules.video.video2dataset.sys.platform", "linux"), \
             mock.patch("modules.video.video2dataset.platform.machine", return_value="aarch64"), \
             mock.patch("modules.video.video2dataset.download", side_effect=fake_download), \
             mock.patch("modules.video.video2dataset.log.WARNING"):
            result = get_ffmpeg()

        self.assertIsNone(result)
        self.assertEqual(seen_urls, [FFMPEG_DOWNLOADS[("7.0.2", "arm64")][0]])

    def test_temp_dir_and_replace_errors_return_none_with_warning(self):
        with mock.patch("modules.video.video2dataset.__file__", self.fake_module), \
             mock.patch("modules.video.video2dataset.sys.platform", "linux"), \
             mock.patch("modules.video.video2dataset.platform.machine", return_value="x86_64"), \
             mock.patch("modules.video.video2dataset.tempfile.TemporaryDirectory", side_effect=PermissionError("read-only")), \
             mock.patch("modules.video.video2dataset.log.WARNING") as warn:
            result = get_ffmpeg()
        self.assertIsNone(result)
        warn.assert_called_once()
        self.assertIn(FFMPEG_DOWNLOADS[("7.0.2", "amd64")][0], warn.call_args[0][0])

        payload = self.make_zip(b"verified-ffmpeg")
        digest = hashlib.sha256(payload).hexdigest()
        url = "https://example.com/ffmpeg-7.0.2-amd64.zip"

        def fake_download(dl_url, dest, progress_callback=None):
            zip_path = os.path.join(dest, "ffmpeg.zip")
            with open(zip_path, "wb") as f:
                f.write(payload)
            return zip_path

        pins = {("7.0.2", "amd64"): (url, digest)}
        with mock.patch("modules.video.video2dataset.__file__", self.fake_module), \
             mock.patch("modules.video.video2dataset.sys.platform", "linux"), \
             mock.patch("modules.video.video2dataset.platform.machine", return_value="x86_64"), \
             mock.patch.dict(FFMPEG_DOWNLOADS, pins, clear=True), \
             mock.patch("modules.video.video2dataset.download", side_effect=fake_download), \
             mock.patch("modules.video.video2dataset.os.replace", side_effect=OSError("busy")), \
             mock.patch("modules.video.video2dataset.log.WARNING") as warn:
            result = get_ffmpeg()
        self.assertIsNone(result)
        warn.assert_called_once()
        self.assertIn(url, warn.call_args[0][0])
        self.assertEqual(os.listdir(self.base_dir), [])


if __name__ == "__main__":
    unittest.main()
