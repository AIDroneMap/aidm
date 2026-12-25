"""
Checks that --radiometric-calibration switches off when no photo in a job is
thermal or carries usable calibration data, and stays on otherwise, including
in mixed jobs.
"""
import contextlib
import io
import os
import shutil
import struct
import tempfile
import unittest
from unittest import mock

import cv2
import piexif
import yaml
from PIL import Image

from modules import config
from modules.arghelpers import find_rerun_stage, save_opts
from modules.multispectral import has_radiometric_calibration
from modules.photo import ODM_Photo
from opensfm import pygeometry, pymap
from opensfm.dataset import DataSet
from opensfm.types import Reconstruction
from stages.dataset import ODMLoadDatasetStage
from stages.run_opensfm import ODMOpenSfMStage

ITALY = (45.0, 9.0)
NO_FIX = (0.0, 0.0)
IMAGE_WIDTH = 200
IMAGE_HEIGHT = 100

XMP_NAMESPACES = (
    'xmlns:drone-dji="http://www.dji.com/drone-dji/1.0/" '
    'xmlns:Camera="http://pix4d.com/camera/1.0/" '
    'xmlns:DLS="http://micasense.com/dls/1.0/" '
    'xmlns:MicaSense="http://micasense.com/micasense/1.0/"'
)


def build_xmp(attrs):
    attr_str = "".join(' %s="%s"' % (k, v) for k, v in attrs.items())
    return (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" %s%s/>'
        '</rdf:RDF></x:xmpmeta>'
    ) % (XMP_NAMESPACES, attr_str)


def make_exif_dict(make="DJI", model="Example", exposure=(1, 1000), iso=100):
    exif = {
        "0th": {
            piexif.ImageIFD.Make: make.encode("ascii"),
            piexif.ImageIFD.Model: model.encode("ascii"),
        },
    }
    exif_ifd = {}
    if exposure is not None:
        exif_ifd[piexif.ExifIFD.ExposureTime] = exposure
    if iso is not None:
        exif_ifd[piexif.ExifIFD.ISOSpeedRatings] = iso
    if exif_ifd:
        exif["Exif"] = exif_ifd
    return exif


def write_jpeg(directory, name, xmp_attrs, exif_dict=None,
               width=IMAGE_WIDTH, height=IMAGE_HEIGHT, color=(120, 120, 120)):
    buf = io.BytesIO()
    save_kwargs = {"format": "JPEG"}
    if exif_dict is not None:
        save_kwargs["exif"] = piexif.dump(exif_dict)
    Image.new("RGB", (width, height), color).save(buf, **save_kwargs)
    jpeg = buf.getvalue()
    payload = b"http://ns.adobe.com/xap/1.0/\x00" + build_xmp(xmp_attrs).encode("utf-8")
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    path = os.path.join(directory, name)
    with open(path, "wb") as f:
        f.write(jpeg[:2] + segment + jpeg[2:])
    return ODM_Photo(path)


class TestRadiometricCalibrationOption(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.projects = 0
        self.new_project()

    def new_project(self):
        self.projects += 1
        self.project = os.path.join(self.tmp, "p%d" % self.projects, "project")
        self.images = os.path.join(self.project, "images")
        os.makedirs(self.images)

    def write_photo(self, name, place=ITALY, make="DJI", model="Example",
                    width=IMAGE_WIDTH, height=IMAGE_HEIGHT,
                    exposure=(1, 1000), iso=100, **tags):
        xmp = {}
        if place is not None:
            xmp["drone-dji:Latitude"] = place[0]
            xmp["drone-dji:Longitude"] = place[1]
            xmp["drone-dji:AbsoluteAltitude"] = 160
        xmp.update({k.replace("_", ":", 1): v for k, v in tags.items()})
        exif_dict = make_exif_dict(make, model, exposure=exposure, iso=iso)
        return write_jpeg(
            self.images, name, xmp, exif_dict=exif_dict, width=width, height=height,
        )

    def args(self, mode):
        args = config.config([
            "--project-path", os.path.dirname(self.project),
            "--radiometric-calibration", mode,
            "--skip-report",
            "project",
        ])
        args.project_path = self.project
        return args

    def load(self, mode):
        args = self.args(mode)
        outputs, log_out, listdir = {}, io.StringIO(), os.listdir
        with contextlib.redirect_stdout(log_out), \
             mock.patch.object(os, "listdir", side_effect=lambda *a: sorted(listdir(*a))):
            ODMLoadDatasetStage("dataset", args).process(args, outputs)
        return args, outputs, log_out.getvalue()

    def write_opensfm_project(self, image_name):
        opensfm_dir = os.path.join(self.project, "opensfm")
        for folder in ("exif", "features", "matches"):
            os.makedirs(os.path.join(opensfm_dir, folder), exist_ok=True)
        image_path = os.path.join(self.images, image_name)
        settings = {"processes": 1, "undistorted_image_format": "tif"}
        with open(os.path.join(opensfm_dir, "config.yaml"), "w") as f:
            yaml.dump(settings, f)
        with open(os.path.join(opensfm_dir, "image_list.txt"), "w") as f:
            f.write(image_path + "\n")

        camera = pygeometry.Camera.create_perspective(0.85, 0.0, 0.0)
        camera.id = "flat"
        camera.width = IMAGE_WIDTH
        camera.height = IMAGE_HEIGHT
        recon = Reconstruction()
        recon.add_camera(camera)
        recon.create_shot(image_name, camera.id, pygeometry.Pose())
        tracks = pymap.TracksManager()
        tracks.add_observation(image_name, "1", pymap.Observation(0.0, 0.0, 0.004, 128, 128, 128, 1))

        data = DataSet(opensfm_dir)
        data.save_camera_models({camera.id: camera})
        data.save_reconstruction([recon])
        data.save_tracks_manager(tracks)

    def test_ordinary_photos_disable_calibration_and_warn(self):
        self.write_photo("a.jpg")
        for mode in ("camera", "camera+sun"):
            with self.subTest(mode=mode):
                args, outputs, log_out = self.load(mode)
                self.assertEqual(args.radiometric_calibration, mode)
                self.assertEqual(outputs["radiometric_calibration"], "none")
                self.assertIn("--radiometric-calibration %s" % mode, log_out)
                self.assertIn("No photo is thermal", log_out)

    def test_repeated_command_does_not_schedule_rerun(self):
        self.write_photo("a.jpg")
        for mode in ("camera", "camera+sun"):
            with self.subTest(mode=mode):
                args, outputs, _ = self.load(mode)
                self.assertEqual(outputs["radiometric_calibration"], "none")
                opts_json = os.path.join(self.project, "options.json")
                save_opts(opts_json, args)
                rerun_stage, opts_diff = find_rerun_stage(
                    opts_json, self.args(mode), config.rerun_stages, config.processopts
                )
                self.assertIsNone(rerun_stage)
                self.assertEqual(opts_diff, {})

    def test_ordinary_photos_match_undistortion_without_option(self):
        results = {}
        for mode in ("none", "camera", "camera+sun"):
            with self.subTest(mode=mode):
                self.new_project()
                self.write_photo("a.jpg", place=None)
                self.write_opensfm_project("a.jpg")
                args, outputs, _ = self.load(mode)
                ODMOpenSfMStage("opensfm", args).process(args, outputs)
                out_path = os.path.join(self.project, "opensfm", "undistorted", "images", "a.jpg.tif")
                with open(out_path, "rb") as f:
                    results[mode] = f.read()
                undistorted = cv2.imread(out_path)
                self.assertIsNotNone(undistorted)
                self.assertGreater(undistorted.mean(), 100)
                self.assertLess(undistorted.mean(), 140)
        self.assertEqual(results["camera"], results["none"])
        self.assertEqual(results["camera+sun"], results["none"])

    def test_thermal_and_calibration_data_keep_option(self):
        cases = (
            ("thermal band", dict(Camera_BandName="LWIR"), ("camera", "camera+sun")),
            ("dji m2ea thermal", dict(make="DJI", model="MAVIC2-ENTERPRISE-ADVANCED", width=640, height=512), ("camera", "camera+sun")),
            ("dji zh20t thermal", dict(make="DJI", model="ZH20T", width=640, height=512), ("camera", "camera+sun")),
            ("horizontal irradiance", dict(Camera_HorizontalIrradiance="1.25"), ("camera", "camera+sun")),
            ("dls horizontal irradiance", dict(DLS_HorizontalIrradiance="1.25"), ("camera", "camera+sun")),
            ("dji irradiance", dict(make="DJI", Camera_Irradiance="0.85"), ("camera", "camera+sun")),
            ("micasense coefficients", dict(MicaSense_RadiometricCalibration="0.001 0.0 0.0"), ("camera", "camera+sun")),
            ("sun sensor with position", dict(Camera_SunSensor="30000"), ("camera+sun",)),
            ("non-dji spectral irradiance with position", dict(make="Sentera", Camera_Irradiance="0.42"), ("camera+sun",)),
        )
        for label, kwargs, keep_modes in cases:
            for mode in ("camera", "camera+sun"):
                with self.subTest(case=label, mode=mode):
                    self.new_project()
                    self.write_photo("a.jpg", **kwargs)
                    args, outputs, log_out = self.load(mode)
                    self.assertEqual(args.radiometric_calibration, mode)
                    if mode in keep_modes:
                        self.assertEqual(outputs["radiometric_calibration"], mode)
                        self.assertNotIn("disabling --radiometric-calibration", log_out)
                    else:
                        self.assertEqual(outputs["radiometric_calibration"], "none")
                        self.assertIn("--radiometric-calibration %s" % mode, log_out)

    def test_sun_sensor_without_position_disables_calibration(self):
        for place in (None, NO_FIX):
            with self.subTest(place=place):
                self.new_project()
                self.write_photo("a.jpg", place=place, Camera_SunSensor="30000")
                args, outputs, log_out = self.load("camera+sun")
                self.assertEqual(args.radiometric_calibration, "camera+sun")
                self.assertEqual(outputs["radiometric_calibration"], "none")
                self.assertIn("--radiometric-calibration camera+sun", log_out)

    def test_mixed_jobs_keep_calibration(self):
        cases = (
            ("rgb and thermal", dict(Camera_BandName="LWIR"), "camera"),
            ("rgb and irradiance", dict(Camera_HorizontalIrradiance="1.25"), "camera"),
            ("rgb and coefficients", dict(MicaSense_RadiometricCalibration="0.001 0.0 0.0"), "camera"),
            ("rgb and positioned sun sensor", dict(Camera_SunSensor="30000"), "camera+sun"),
        )
        for label, special_kwargs, mode in cases:
            with self.subTest(case=label, mode=mode):
                self.new_project()
                self.write_photo("rgb.jpg")
                self.write_photo("band.jpg", **special_kwargs)
                args, outputs, log_out = self.load(mode)
                self.assertEqual(args.radiometric_calibration, mode)
                self.assertEqual(outputs["radiometric_calibration"], mode)
                self.assertNotIn("disabling --radiometric-calibration", log_out)

    def test_invalid_calibration_coefficients_disable_calibration(self):
        self.write_photo("bad_coeff.jpg", MicaSense_RadiometricCalibration="0.1 invalid 0.3")
        args, outputs, log_out = self.load("camera")
        self.assertEqual(args.radiometric_calibration, "camera")
        self.assertEqual(outputs["radiometric_calibration"], "none")
        self.assertIn("--radiometric-calibration camera", log_out)

    def test_has_radiometric_calibration_edge_values(self):
        photo = self.write_photo("zero_sun.jpg", Camera_SunSensor="0")
        self.assertFalse(has_radiometric_calibration(photo, use_sun_sensor=True))
        self.assertFalse(has_radiometric_calibration(photo, use_sun_sensor=False))

        photo = self.write_photo("zero_irr.jpg", Camera_HorizontalIrradiance="0")
        self.assertTrue(has_radiometric_calibration(photo, use_sun_sensor=False))
        self.assertTrue(has_radiometric_calibration(photo, use_sun_sensor=True))

        photo = self.write_photo("bad_coeff.jpg", MicaSense_RadiometricCalibration="0.1 0.2")
        self.assertFalse(has_radiometric_calibration(photo, use_sun_sensor=False))

        photo = self.write_photo("invalid_coeff.jpg", MicaSense_RadiometricCalibration="0.1 invalid 0.3")
        self.assertFalse(has_radiometric_calibration(photo, use_sun_sensor=False))


if __name__ == "__main__":
    unittest.main()
