"""The bands of a multispectral camera land on the primary band.

The tests make their own images. A field with crop rows lies in the plane that
all bands share, and each lens sees it through its own calibration: the steps of
the DJI Mavic 3M image processing guide in their own order, while the engine
follows them backwards.
"""
import contextlib
import functools
import io
import os
import tempfile
import time
import unittest
from unittest import mock

import cv2
import numpy as np
from PIL import Image

from modules import multispectral
from modules.photo import ODM_Photo

WIDTH, HEIGHT = 900, 700
MARGIN = 150
ROW = 34 # pixels between two crop rows

# fx, fy, cx, cy, k1, k2, p1, p2, k3 and the homography to the shared plane
GREEN = ((760, 758, -1.5, -7, 0.03, -0.08, -0.001, -0.0005, 0.01),
         (0.991, 0.0145, 4.6, -0.0152, 0.997, 12.0, -1.9e-6, 8.8e-7, 1))
NIR = ((766, 764, -8, 6, -0.05, -0.03, 0.001, -0.0008, 0.0),
       (0.991, -0.0062, 14.0, 0.0049, 0.9925, -9.0, 1.3e-6, 1.8e-8, 1))
# A lens without distortion, for the search with a single homography
FLAT_GREEN = ((760, 760, 0, 0, 0, 0, 0, 0, 0), (1, 0, 0, 0, 1, 0, 0, 0, 1))
FLAT_NIR = ((760, 760, 0, 0, 0, 0, 0, 0, 0), (0.995, 0.006, 8.0, -0.006, 0.995, -5.0, 0, 0, 1))


@functools.lru_cache(maxsize=8)
def field(seed, size=(WIDTH, HEIGHT)):
    """Crop rows with plants, gaps and soil, all of it different in each capture"""
    rng = np.random.default_rng(seed)
    h, w = size[1] + 2 * MARGIN, size[0] + 2 * MARGIN
    noise = lambda size: cv2.GaussianBlur(rng.standard_normal((h, w)).astype(np.float32), (0, 0), size) * size
    rows = 0.5 + 0.5 * np.cos(2 * np.pi * np.arange(w, dtype=np.float32) / ROW)
    plants = (noise(12) > -0.25).astype(np.float32)
    image = 0.25 + 0.4 * rows * cv2.GaussianBlur(plants, (0, 0), 1.5) + 0.12 * noise(2.5)
    return np.clip(image, 0.02, 0.98)


def to_shared_plane(points, calibration, size=(WIDTH, HEIGHT)):
    """Undistort pixels of a raw image, then apply its homography"""
    width, height = size
    (fx, fy, cx, cy, *distortion), homography = calibration
    camera = np.array([[fx, 0, width / 2 + cx], [0, fy, height / 2 + cy], [0, 0, 1]])
    points = cv2.undistortPoints(points.reshape(-1, 1, 2).astype(np.float64), camera, np.array(distortion, dtype=np.float64), P=camera)
    return cv2.perspectiveTransform(points, np.array(homography, dtype=np.float64).reshape(3, 3)).reshape(-1, 2)


def pixels(size=(WIDTH, HEIGHT)):
    return np.dstack(np.meshgrid(np.arange(size[0]), np.arange(size[1])))


class TestBandAlignment(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.images = tmp.name

    def make_photo(self, capture, band, scene, lens, shift=(0, 0), tags=None, model="M3M"):
        """
        :param lens the calibration of the lens that takes the photo
        :param shift pixels of the shared plane that the calibration does not know
        :param tags the calibration written into the photo, None to write none
        """
        seen = (to_shared_plane(pixels(), lens) + np.array(shift) + MARGIN).astype(np.float32).reshape(HEIGHT, WIDTH, 2)
        image = cv2.remap(scene, seen, None, cv2.INTER_LINEAR)

        xmp = 'drone-dji:CaptureUUID="capture%s" Camera:BandName="%s"' % (capture, band)
        if tags is not None:
            xmp += ' drone-dji:DewarpData="2023-02-02;%s" drone-dji:CalibratedHMatrix="%s"' % tuple(",".join(map(str, t)) for t in tags)
            xmp += ' drone-dji:CalibratedOpticalCenterX="%f" drone-dji:CalibratedOpticalCenterY="%f"' % (WIDTH / 2, HEIGHT / 2)
        packet = ('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
                  '<rdf:Description xmlns:Camera="http://pix4d.com/camera/1.0/" xmlns:drone-dji="http://www.dji.com/drone-dji/1.0/" '
                  '%s/></rdf:RDF></x:xmpmeta>' % xmp)

        path = os.path.join(self.images, "%04d_%s.TIF" % (capture, band))
        Image.fromarray((image * 60000).astype(np.uint16)).save(path, tiffinfo={271: "DJI", 272: model, 700: packet.encode()})
        return ODM_Photo(path)

    def make_job(self, green, nir, shifts=((0, 0),) * 4, tags=None, model="M3M", inverted=False):
        """
        Photos of two bands, one capture for each shift
        :param inverted the near infrared shows dark what is bright in the green
        """
        green_tags, nir_tags = tags or (None, None)
        bands = [{'name': 'Green', 'photos': []}, {'name': 'NIR', 'photos': []}]
        for i, shift in enumerate(shifts):
            scene = field(i)
            bands[0]['photos'].append(self.make_photo(i, 'Green', scene, green, tags=green_tags, model=model))
            bands[1]['photos'].append(self.make_photo(i, 'NIR', 1 - scene if inverted else scene, nir, shift, nir_tags, model))
        s2p, _ = multispectral.compute_band_maps(bands, 'Green')
        return bands, s2p

    def align(self, bands, s2p):
        """Return the function for the near infrared band, and what the user reads"""
        with contextlib.redirect_stdout(io.StringIO()) as out:
            alignment = multispectral.compute_band_alignment(bands, 'Green', self.images, s2p)
        self.assertEqual(list(alignment), ['NIR'])
        return alignment['NIR'], out.getvalue()

    def errors(self, align, photo, green, nir, shift=(0, 0)):
        """
        Distance in pixels between where the band shows a place and where the
        green band shows it, over the image. The band is replaced with images
        of its own pixel coordinates, so this needs no matching.
        """
        x, y = (align(photo, c.astype(np.float32)[:, :, np.newaxis]) for c in np.moveaxis(pixels(), 2, 0))
        self.assertEqual(x.shape, (HEIGHT, WIDTH))
        inside = (slice(60, -60), slice(60, -60))
        there = to_shared_plane(np.dstack((x, y))[inside], nir) + np.array(shift)
        here = to_shared_plane(pixels()[inside], green)
        return np.linalg.norm(there - here, axis=1)

    def test_calibration_and_shift(self):
        # The second is that of a flight a few meters above the ground
        for shift in [(1.6, -2.3), (30.0, -12.0)]:
            with self.subTest(shift=shift):
                bands, s2p = self.make_job(GREEN, NIR, [shift] * 4, tags=(GREEN, NIR), inverted=True)
                align, _ = self.align(bands, s2p)
                # No single homography follows the distortion of both lenses this well
                self.assertLess(self.errors(align, bands[1]['photos'][0], GREEN, NIR, shift).max(), 0.5)

    def test_one_row_off_is_refused(self):
        bands, s2p = self.make_job(GREEN, NIR, tags=(GREEN, NIR), inverted=True)
        captures = [(p, s2p[p.filename]) for p in bands[1]['photos']]
        for rows, expected in [(0, True), (1, False), (-1, False), (3, False)]:
            with self.subTest(rows=rows):
                align = multispectral.align_with_calibration(s2p, (rows * ROW, 0))
                self.assertEqual(multispectral.check_alignment(align, captures, self.images, 1)['confirmed'], expected)

    def test_wrong_calibration_falls_back_to_the_search(self):
        wrong = ((760, 760, 0, 0, 0.35, 0, 0, 0, 0), FLAT_NIR[1])
        bands, s2p = self.make_job(FLAT_GREEN, FLAT_NIR, tags=(FLAT_GREEN, wrong))
        align, _ = self.align(bands, s2p)
        self.assertLess(np.percentile(self.errors(align, bands[1]['photos'][0], FLAT_GREEN, FLAT_NIR), 90), 1)

    def test_missing_tags_use_the_search(self):
        for tags, model in [(None, "M3M"), ((FLAT_GREEN, FLAT_NIR), "Another camera")]:
            with self.subTest(model=model):
                bands, s2p = self.make_job(FLAT_GREEN, FLAT_NIR, tags=tags, model=model)
                align, _ = self.align(bands, s2p)
                self.assertLess(np.percentile(self.errors(align, bands[1]['photos'][0], FLAT_GREEN, FLAT_NIR), 90), 1)

    def test_nothing_holds_keeps_the_calibration(self):
        # Each capture is shifted in its own way, so nothing fits all of them
        bands, s2p = self.make_job(GREEN, NIR, [(0, 0), (25, 0), (0, 25), (-25, -10)], tags=(GREEN, NIR))
        align, out = self.align(bands, s2p)
        self.assertLess(self.errors(align, bands[1]['photos'][0], GREEN, NIR).max(), 0.1)
        self.assertRegex(out, r"\[WARNING\] No alignment of band NIR could be confirmed")

    def test_unusable_calibration(self):
        photo = self.make_photo(0, 'NIR', field(0), NIR, tags=NIR)
        self.assertIsNotNone(photo.get_band_calibration())
        for attr, value in [('dewarp_data', None), ('calibrated_hmatrix', None), ('optical_center_x', None),
                            ('dewarp_data', "2023-02-02;1,2,3"), ('dewarp_data', "2023-02-02;1,2,3,4,x,6,7,8,9"),
                            ('calibrated_hmatrix', "1,0,0"), ('calibrated_hmatrix', "0,0,0,0,0,0,0,0,0"),
                            ('width', WIDTH // 2), ('camera_model', "FC6360")]:
            with self.subTest(attr=attr, value=value):
                original = getattr(photo, attr)
                setattr(photo, attr, value)
                self.assertIsNone(photo.get_band_calibration())
                setattr(photo, attr, original)


class TestCalibrationRest(unittest.TestCase):
    """
    What the calibration leaves after one shift. These photos have more tiles
    than those above, and the near infrared shows dark what is bright in the green.
    """
    SIZE = (1200, 920)
    GREEN = ((1400, 1396, -1.5, -7, 0.03, -0.08, -0.001, -0.0005, 0.01), GREEN[1])
    NIR = ((1411, 1407, -8, 6, 0.02, -0.06, 0.001, -0.0008, 0.0), NIR[1])
    SHIFT = (6.0, -4.0)
    GROWTH = 0.005 # 3.8 pixels in the corners

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.images = tmp.name
        self.middle = np.array(self.SIZE) / 2

    def seen(self, band, shift, rest):
        """Where each pixel of a photo lies in the field, without the margin"""
        if band == 'Green':
            return to_shared_plane(pixels(self.SIZE), self.GREEN, self.SIZE)
        points = to_shared_plane(pixels(self.SIZE), self.NIR, self.SIZE)
        return points + (points - self.middle) @ np.array(rest).T + shift

    def write(self, name, capture, image, calibration):
        dewarp, matrix = (",".join(map(str, t)) for t in calibration)
        packet = ('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
                  '<rdf:Description xmlns:Camera="http://pix4d.com/camera/1.0/" xmlns:drone-dji="http://www.dji.com/drone-dji/1.0/" '
                  'drone-dji:CaptureUUID="capture%s" Camera:BandName="%s" drone-dji:DewarpData="2023-02-02;%s" drone-dji:CalibratedHMatrix="%s" '
                  'drone-dji:CalibratedOpticalCenterX="%f" drone-dji:CalibratedOpticalCenterY="%f"/></rdf:RDF></x:xmpmeta>'
                  % (capture, name, dewarp, matrix, *self.middle))
        path = os.path.join(self.images, "%04d_%s.TIF" % (capture, name))
        Image.fromarray((image * 60000).astype(np.uint16)).save(path, tiffinfo={271: "DJI", 272: "M3M", 700: packet.encode()})
        return ODM_Photo(path)

    def make_job(self, shifts=(SHIFT,) * 4, rest=((0, 0), (0, 0)), plain=None, other=0.0):
        """
        :param rest matrix that moves the near infrared around the middle, on top of the shift
        :param plain part of the photos without any detail, as (rows, columns)
        :param other how much of the near infrared the green does not show, from 0 to 1
        """
        bands = [{'name': 'Green', 'photos': []}, {'name': 'NIR', 'photos': []}]
        for i, shift in enumerate(shifts):
            scene = field(i, self.SIZE)
            scenes = {'Green': scene, 'NIR': (1 - other) * (1 - scene) + other * field(100 + i, self.SIZE)}
            for band, calibration in zip(bands, (self.GREEN, self.NIR)):
                x, y = cv2.split((self.seen(band['name'], shift, rest) + MARGIN).astype(np.float32).reshape(*self.SIZE[::-1], 2))
                image = cv2.remap(scenes[band['name']], x, y, cv2.INTER_LINEAR)
                if plain is not None:
                    image[plain] = 0.5
                band['photos'].append(self.write(band['name'], i, image, calibration))
        s2p, _ = multispectral.compute_band_maps(bands, 'Green')
        return bands, s2p

    def align(self, bands, s2p, max_concurrency=1):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            alignment = multispectral.compute_band_alignment(bands, 'Green', self.images, s2p, max_concurrency)
        return alignment['NIR'], out.getvalue()

    def errors(self, align, photo, shift=SHIFT, rest=((0, 0), (0, 0))):
        """Distance in pixels between the band and the green band, over the image"""
        shape = (*self.SIZE[::-1], 2)
        field_x, field_y = cv2.split(self.seen('NIR', shift, rest).astype(np.float32).reshape(shape))
        there = np.dstack([align(photo, c[:, :, np.newaxis]) for c in (field_x, field_y)])
        here = self.seen('Green', None, None).reshape(shape)
        inside = (slice(60, -60), slice(60, -60))
        return np.linalg.norm(there - here, axis=2)[inside]

    def assertWithinLimits(self, errors):
        self.assertLess(np.median(errors), 1)
        self.assertLess(np.percentile(errors, 90), 2)

    def no_search(self):
        """The search finds nothing in these photos, so that a test shows what is left without it"""
        return mock.patch.object(multispectral, 'compute_homography', return_value=(None, (None, None), None))

    def test_scale(self):
        for shear in (0, 0.0006):
            with self.subTest(shear=shear):
                rest = ((self.GROWTH, shear), (0, self.GROWTH))
                bands, s2p = self.make_job(rest=rest)
                with self.no_search():
                    align, out = self.align(bands, s2p)
                self.assertRegex(out, r"NIR band moved by .* compared with the Green band: \d+ of \d+ tiles match, .*Not confirmed: the median is above the limit")
                self.assertRegex(out, r"NIR band will be aligned using .* and a scale of 0\.995")
                errors = self.errors(align, bands[1]['photos'][0], rest=rest)
                self.assertWithinLimits(errors)
                if shear == 0:
                    self.assertLess(errors.max(), 0.5)

    def test_shift_alone_is_kept_when_it_is_confirmed(self):
        bands, s2p = self.make_job(rest=((0.0005, 0), (0, 0.0005)))
        with mock.patch.object(multispectral, 'measure_shift_and_scale') as measure:
            _, out = self.align(bands, s2p)
        measure.assert_not_called()
        self.assertRegex(out, r"NIR band will be aligned using the calibration in the images and a shift of \(-\d\.\d+, \d\.\d+\) pixels")

    def test_scale_is_refused(self):
        lower = slice(int(self.SIZE[1] * 0.55), None)
        cases = [("moves the corners too far", dict(rest=((0.0085, 0), (0, 0.0085))), "above the limit of 5.0"),
                 ("lower part without detail", dict(rest=((self.GROWTH, 0), (0, self.GROWTH)), plain=(lower, slice(None))), "do not cover the image")]
        for name, job, reason in cases:
            with self.subTest(name):
                bands, s2p = self.make_job(**job)
                fit, report = multispectral.measure_shift_and_scale([(p, s2p[p.filename]) for p in bands[1]['photos']], self.images, s2p, 1)
                self.assertIsNone(fit)
                self.assertIn(reason, report)

    def test_bad_tiles_do_not_move_the_fit(self):
        x, y = np.meshgrid(np.linspace(-600, 600, 6), np.linspace(-400, 400, 4))
        places = np.column_stack((x.ravel(), y.ravel()))
        offsets = np.array([3.0, -2.0]) + 0.002 * places
        offsets[[0, 5, 11, 17]] += [7, -6]
        shift, scale = multispectral.fit_shift_and_scale(places, offsets)
        np.testing.assert_allclose([*shift, scale], [3, -2, 0.002], atol=0.02)

    def test_one_row_off_is_refused_with_a_scale(self):
        rest = ((self.GROWTH, 0), (0, self.GROWTH))
        bands, s2p = self.make_job(rest=rest)
        captures = [(p, s2p[p.filename]) for p in bands[1]['photos']]
        for rows, expected in [(0, True), (1, False), (-1, False)]:
            with self.subTest(rows=rows):
                align = multispectral.align_with_calibration(s2p, (rows * ROW - self.SHIFT[0], -self.SHIFT[1]), -self.GROWTH)
                self.assertEqual(multispectral.check_alignment(align, captures, self.images, 1)['confirmed'], expected)

    def test_unconfirmed_shift_is_better_than_none(self):
        # A shear that one scale cannot follow
        rest = ((0, 0.009), (0, 0))
        bands, s2p = self.make_job(rest=rest)
        with self.no_search():
            align, out = self.align(bands, s2p)
        self.assertRegex(out, r"\[WARNING\] No alignment of band NIR could be confirmed .* and a shift of .* It was \d\.\d pixels off, less than the calibration alone")
        errors = self.errors(align, bands[1]['photos'][0], rest=rest)
        self.assertLess(np.median(errors), 3)
        self.assertLess(np.median(errors), np.hypot(*self.SHIFT) / 2)

    def test_unconfirmed_shift_one_row_off_is_dropped(self):
        # The captures that are checked are one row off from those that are
        # measured. With the second shift that is still closer than no shift.
        for x, row in [(6, ROW), (50, -ROW)]:
            with self.subTest(x=x):
                bands, s2p = self.make_job([(x + row, -4), (x, -4)] * 2)
                with self.no_search():
                    align, out = self.align(bands, s2p)
                self.assertRegex(out, r"\[WARNING\] .* will use the calibration in the images alone. The band can be off by the shift that could not be measured\. Check")
                errors = self.errors(align, bands[1]['photos'][1], (x, -4))
                self.assertAlmostEqual(np.median(errors), np.hypot(x, -4), delta=0.5)

    def test_other_content_keeps_the_calibration(self):
        bands, s2p = self.make_job(other=0.85)
        with self.no_search():
            align, out = self.align(bands, s2p)
        self.assertRegex(out, r"\[WARNING\] .* will use the calibration in the images alone. The band can be off by the shift that could not be measured")
        self.assertAlmostEqual(np.median(self.errors(align, bands[1]['photos'][0])), np.hypot(*self.SHIFT), delta=0.1)

    def test_two_groups_of_captures(self):
        # As two lines of a flight that need two shifts. Captures 0 and 2 are
        # measured, 1 and 3 are checked, so each half holds both groups or one.
        for apart, order, confirmed in [(1.4, (0, 0, 1, 1), True), (1.4, (0, 1, 0, 1), False), (5.0, (0, 0, 1, 1), False)]:
            with self.subTest(apart=apart, order=order):
                shifts = [(self.SHIFT[0] + apart * (group - 0.5), self.SHIFT[1]) for group in order]
                bands, s2p = self.make_job(shifts)
                with self.no_search():
                    align, out = self.align(bands, s2p)
                self.assertEqual("could be confirmed" not in out, confirmed)
                if confirmed:
                    self.assertWithinLimits(np.array([self.errors(align, p, shift) for p, shift in zip(bands[1]['photos'], shifts)]))

    def test_order_of_the_photos(self):
        # Half of the captures need another shift, so the pick decides the result
        shifts = [(self.SHIFT[0] + 0.3 * i, self.SHIFT[1]) for i in range(5)]
        bands, s2p = self.make_job(shifts)
        photo = bands[1]['photos'][0]
        image = multispectral.read_gray(os.path.join(self.images, photo.filename))
        results = set()
        for order, threads in [((0, 1, 2, 3, 4), 1), ((4, 2, 0, 3, 1), 1), ((1, 0, 4, 2, 3), 3)]:
            shuffled = [{'name': band['name'], 'photos': [band['photos'][i] for i in order]} for band in bands]
            align, _ = self.align(shuffled, s2p, threads)
            results.add(align(photo, image).tobytes())
        self.assertEqual(len(results), 1)


class TestCheckAlignment(unittest.TestCase):
    def test_a_refusal_names_the_limit(self):
        far = [(0.5, 0)] * 8 + [(3, 0)] * 2
        cases = [([(0.5, 0)] * 10, 20, True, []),
                 ([(0.5, 0)] * 10, 21, False, ["less than half of the tiles match"]),
                 ([(0, 1.2)] * 10, 10, False, ["the median is above the limit of 1.0"]),
                 (far, 10, False, ["the 90th percentile is above the limit of 2.0"]),
                 ([(9, 9)] * 2, 10, False, ["less than half", "the median", "the 90th percentile"]),
                 ([], 10, False, ["less than half of the tiles match"]),
                 ([], 0, False, ["less than half of the tiles match"])]
        for offsets, tiles, confirmed, reasons in cases:
            with self.subTest(offsets=offsets, tiles=tiles):
                measured = np.array(offsets, dtype=float).reshape(-1, 2), None, tiles
                with mock.patch.object(multispectral, 'measure_offsets', return_value=measured):
                    check = multispectral.check_alignment(None, [], None, 1)
                self.assertEqual(check['confirmed'], confirmed)
                self.assertTrue(check['report'].startswith("%d of %d tiles match" % (len(offsets), tiles)))
                self.assertEqual("Not confirmed" in check['report'], not confirmed)
                for reason in reasons:
                    self.assertIn(reason, check['report'])


class TestSearchCandidates(unittest.TestCase):
    """The search of a band whose calibration does not hold, on photos of a flat field"""
    make_photo = TestBandAlignment.make_photo
    make_job = TestBandAlignment.make_job
    align = TestBandAlignment.align
    errors = TestBandAlignment.errors
    setUp = TestBandAlignment.setUp

    WRONG = ((760, 760, 0, 0, 0.35, 0, 0, 0, 0), FLAT_NIR[1])
    # From the near infrared to the green
    RIGHT = np.array(FLAT_NIR[1], dtype=np.float64).reshape(3, 3)

    def matrix(self, dx):
        matrix = self.RIGHT.copy()
        matrix[0, 2] += dx
        return matrix

    def run_search(self, moves, order=None, max_concurrency=1):
        """
        :param moves how many pixels the match of each capture is off
        """
        bands, s2p = self.make_job(FLAT_GREEN, FLAT_NIR, ((0, 0),) * len(moves), tags=(FLAT_GREEN, self.WRONG))
        if order is not None:
            bands = [{'name': band['name'], 'photos': [band['photos'][i] for i in order]} for band in bands]
        searched = []

        def compute_homography(image, primary_image):
            capture = int(os.path.basename(image)[:4])
            searched.append(capture)
            return self.matrix(moves[capture]), (WIDTH, HEIGHT), 'feat'

        with mock.patch.object(multispectral, 'compute_homography', compute_homography):
            align, out = self.align(bands, s2p)
        return align, out, bands, searched

    def test_a_later_candidate_is_confirmed(self):
        # Captures 0, 2, 4, 6 and 8 are searched. Three of them agree on a wrong place
        moves = [8, 0, 8.5, 0, 0, 0, 8.2, 0, 0.2]
        align, out, bands, _ = self.run_search(moves)
        self.assertIn("NIR band will be aligned using warp matrix", out)
        self.assertLess(np.percentile(self.errors(align, sorted(bands[1]['photos'], key=lambda p: p.filename)[0], FLAT_GREEN, FLAT_NIR), 90), 1)

    def test_no_candidate_is_confirmed(self):
        _, out, _, _ = self.run_search([ROW] * 5)
        self.assertNotIn("NIR band will be aligned using warp matrix", out)
        self.assertRegex(out, r"\[WARNING\] No alignment of band NIR could be confirmed")

    def test_captures_that_check_are_not_searched(self):
        for order in [(0, 1, 2, 3, 4), (3, 1, 4, 0, 2)]:
            with self.subTest(order=order):
                _, _, _, searched = self.run_search([0] * 5, order)
                self.assertEqual(searched, [0, 2, 4])

    def test_enough_matches_in_the_order_of_the_photos(self):
        # Every third photo matches, and some take longer than the ones after them
        photos = [mock.Mock(filename="%04d.TIF" % i) for i in range(40)]
        s2p = {p.filename: p for p in photos}

        def compute_homography(image, primary_image):
            number = int(os.path.basename(image)[:4])
            time.sleep(0.002 * (number % 5))
            # The feature matching draws random numbers of OpenCV
            matrix = np.eye(3) + cv2.randu(np.zeros((3, 3)), 0, 0.1)
            return (matrix, (WIDTH, HEIGHT), 'feat') if number % 3 == 0 else (None, (None, None), None)

        with mock.patch.object(multispectral, 'compute_homography', compute_homography), contextlib.redirect_stdout(io.StringIO()):
            matches = multispectral.find_matches(photos, self.images, s2p, max_concurrency=4, max_samples=8)
        self.assertEqual([m['filename'] for m in matches], ["%04d.TIF" % i for i in range(0, 24, 3)])
        self.assertEqual(len({m['warp_matrix'].tobytes() for m in matches}), 1)


class TestPickMatch(unittest.TestCase):
    def matches(self, *shifts):
        """Matrices with a little rotation each, the first with the most common one"""
        result = []
        for angle, (dx, dy) in zip([4e-4, 1e-4, 2e-4, 3e-4, 5e-4, 6e-4, 7e-4], shifts):
            matrix = np.array([[1, -angle, dx], [angle, 1, dy], [0, 0, 1]])
            result.append({'warp_matrix': matrix, 'eigvals': np.linalg.eigvals(matrix), 'dimension': (WIDTH, HEIGHT)})
        return result

    def test_one_row_off_is_not_picked(self):
        # The eigenvalues alone would take the first, which is one row off
        matches = self.matches((ROW, 0), (0, 0), (0.5, 1), (1, 0), (0, 1), (ROW, 1), (1, 1))
        picked = multispectral.pick_match(matches)
        self.assertIs(min(matches, key=lambda m: m['score']), matches[0])
        self.assertLess(abs(picked['warp_matrix'][0, 2]), 2)

    def test_matches_that_agree_keep_the_most_common_eigenvalues(self):
        # The first is at the edge of the others, but not further than they scatter
        matches = self.matches((3, 0), (0, 0), (0.5, 1), (1, 0), (0, 1), (0, 0.5), (1, 1))
        self.assertIs(multispectral.pick_match(matches), matches[0])

    def test_no_matches(self):
        self.assertIsNone(multispectral.pick_match([]))


class TestBandSizeAlignment(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.images = tmp.name

    def make_pair(self, main_size, band_size, shift):
        """Write a main image and a band image shifted by (dx, dy) main pixels"""
        mw, mh = main_size
        bw, bh = band_size
        dx, dy = shift
        pad = 40
        rng = np.random.default_rng(7)
        sh, sw = mh + 2 * pad, mw + 2 * pad
        noise = lambda size: cv2.GaussianBlur(rng.standard_normal((sh, sw)).astype(np.float32), (0, 0), size) * size
        scene = 0.5 + 0.25 * noise(8) + 0.15 * noise(3) + 0.08 * noise(1.2)
        for _ in range(100):
            cx = int(rng.integers(20, sw - 20))
            cy = int(rng.integers(20, sh - 20))
            cv2.circle(scene, (cx, cy), int(rng.integers(4, 16)), float(rng.uniform(0.05, 0.95)), -1)
        scene = np.clip(scene, 0.02, 0.98).astype(np.float32)

        mx, my = np.meshgrid(np.arange(mw, dtype=np.float32), np.arange(mh, dtype=np.float32))
        main_img = cv2.remap(scene, mx + pad, my + pad, cv2.INTER_LINEAR)

        sx, sy = mw / bw, mh / bh
        bx, by = np.meshgrid(np.arange(bw, dtype=np.float32), np.arange(bh, dtype=np.float32))
        band_img = cv2.remap(scene, (bx + 0.5) * sx - 0.5 + dx + pad, (by + 0.5) * sy - 0.5 + dy + pad, cv2.INTER_LINEAR)

        main_path = os.path.join(self.images, "main.TIF")
        band_path = os.path.join(self.images, "band.TIF")
        Image.fromarray((main_img * 60000).astype(np.uint16)).save(main_path)
        Image.fromarray((band_img * 60000).astype(np.uint16)).save(band_path)
        return band_path, main_path

    def alignment_error(self, warp_matrix, dimension, band_size, shift, input_size=None):
        """Mean pixel error of align_image on the interior of the main grid"""
        mw, mh = dimension
        bw, bh = band_size
        dx, dy = shift
        sx, sy = mw / bw, mh / bh
        bx, by = np.meshgrid(np.arange(bw, dtype=np.float32), np.arange(bh, dtype=np.float32))
        coords = np.dstack((bx, by))
        if input_size is not None and input_size != band_size:
            coords = cv2.resize(coords, input_size, interpolation=cv2.INTER_LANCZOS4)
        aligned = multispectral.align_image(coords, warp_matrix, dimension)
        self.assertEqual(aligned.shape[:2], (mh, mw))

        margin_y, margin_x = max(20, mh // 8), max(20, mw // 8)
        inside = (slice(margin_y, -margin_y), slice(margin_x, -margin_x))
        mx, my = np.meshgrid(np.arange(mw, dtype=np.float32), np.arange(mh, dtype=np.float32))
        there_x = (aligned[:, :, 0][inside] + 0.5) * sx - 0.5 + dx
        there_y = (aligned[:, :, 1][inside] + 0.5) * sy - 0.5 + dy
        return float(np.hypot(there_x - mx[inside], there_y - my[inside]).mean())

    def test_different_band_sizes_land_on_main_grid(self):
        cases = [
            ("half-feat", (680, 520), (340, 260), (14.0, -9.0), "feat", 1.0),
            ("half-ecc", (640, 480), (320, 240), (8.0, -5.0), "ecc", 1.0),
            ("thermal-ecc", (640, 480), (160, 120), (14.0, -9.0), "ecc", 1.5),
            ("larger-feat", (480, 360), (720, 540), (14.0, -9.0), "feat", 1.0),
            ("larger-ecc", (160, 120), (320, 240), (4.0, -3.0), "ecc", 1.0),
            ("aspect-feat", (640, 480), (400, 240), (14.0, -9.0), "feat", 1.0),
            ("aspect-ecc", (640, 480), (240, 120), (14.0, -9.0), "ecc", 1.5),
            ("same-height-feat", (640, 480), (400, 480), (14.0, -9.0), "feat", 1.0),
            ("same-height-ecc", (320, 240), (200, 240), (6.0, -4.0), "ecc", 1.0),
        ]
        for name, main_size, band_size, shift, expected_algo, max_err in cases:
            with self.subTest(case=name):
                band_path, main_path = self.make_pair(main_size, band_size, shift)
                with contextlib.redirect_stdout(io.StringIO()):
                    warp_matrix, dimension, algo = multispectral.compute_homography(band_path, main_path)
                self.assertEqual(algo, expected_algo)
                self.assertEqual(dimension, main_size)
                self.assertLess(self.alignment_error(warp_matrix, dimension, band_size, shift), max_err)

    def test_pixel_center_offset_with_rotation_scale_and_perspective(self):
        mw, mh = 640, 480
        bw, bh = 160, 120
        sx, sy = mw / bw, mh / bh

        def scene(x, y):
            return (0.5
                    + 0.18 * np.sin(2 * np.pi * x / 97.0) * np.cos(2 * np.pi * y / 83.0)
                    + 0.15 * np.sin(2 * np.pi * (x + 0.7 * y) / 131.0)
                    + 0.12 * np.cos(2 * np.pi * (0.6 * x - y) / 109.0)).astype(np.float32)

        mx, my = np.meshgrid(np.arange(mw, dtype=np.float64), np.arange(mh, dtype=np.float64))
        main_img = scene(mx, my)

        m_main = np.vstack([cv2.getRotationMatrix2D(((mw - 1) / 2.0, (mh - 1) / 2.0), 8.0, 0.85), [0, 0, 1]])
        h_true = np.linalg.inv(m_main)
        h_true[2, 0] = 1.5e-4
        h_true[2, 1] = -1.0e-4

        bx, by = np.meshgrid(np.arange(bw, dtype=np.float64), np.arange(bh, dtype=np.float64))
        p_in = np.dstack(((bx + 0.5) * sx - 0.5, (by + 0.5) * sy - 0.5))
        p_scene = cv2.perspectiveTransform(p_in, h_true)
        band_img = scene(p_scene[:, :, 0], p_scene[:, :, 1])

        main_path = os.path.join(self.images, "main.TIF")
        band_path = os.path.join(self.images, "band.TIF")
        Image.fromarray((np.clip(main_img, 0, 1) * 60000).astype(np.uint16)).save(main_path)
        Image.fromarray((np.clip(band_img, 0, 1) * 60000).astype(np.uint16)).save(band_path)

        with contextlib.redirect_stdout(io.StringIO()):
            warp_matrix, dimension, algo = multispectral.compute_homography(band_path, main_path)

        self.assertEqual(algo, "ecc")
        self.assertEqual(dimension, (mw, mh))
        pts = np.array([[[mw * x, mh * y]] for y in (0.25, 0.5, 0.75) for x in (0.25, 0.5, 0.75)], dtype=np.float64)
        expected = cv2.perspectiveTransform(pts, h_true)
        mapped = cv2.perspectiveTransform(pts, warp_matrix)
        self.assertLess(float(np.linalg.norm(mapped - expected, axis=2).mean()), 0.25)

    def test_pick_match_uses_main_grid_for_smaller_band(self):
        main_size = (680, 520)
        band_size = (340, 260)
        shift = (8.0, 0.0)
        band_path, main_path = self.make_pair(main_size, band_size, shift)
        with contextlib.redirect_stdout(io.StringIO()):
            warp_matrix, dimension, algo = multispectral.compute_homography(band_path, main_path)
        self.assertEqual(algo, "feat")
        identity = np.eye(3, dtype=np.float64)
        # An 8 px main-grid shift is only 4 px on the half-size band, so pick_match
        # must still tell it apart from the identity at max_distance=5.0.
        picked = multispectral.pick_match([
            {'warp_matrix': warp_matrix, 'eigvals': np.linalg.eigvals(warp_matrix), 'dimension': dimension},
            {'warp_matrix': identity, 'eigvals': np.linalg.eigvals(identity), 'dimension': dimension},
        ], max_distance=5.0)
        self.assertEqual(picked['disagree'], 1)

    def test_thermal_prescaled_to_main_or_larger_band(self):
        main_size = (640, 480)
        thermal_size = (160, 120)
        larger_size = (960, 720)
        shift = (14.0, -9.0)
        band_path, main_path = self.make_pair(main_size, thermal_size, shift)
        with contextlib.redirect_stdout(io.StringIO()):
            warp_matrix, dimension, algo = multispectral.compute_homography(band_path, main_path)
        self.assertEqual(algo, "ecc")
        for prescaled in (main_size, larger_size):
            with self.subTest(prescaled=prescaled):
                err = self.alignment_error(warp_matrix, dimension, thermal_size, shift, input_size=prescaled)
                self.assertLess(err, 1.5)

    def test_same_size_matrix_is_unchanged(self):
        size = (480, 360)
        shift = (14.0, -9.0)
        band_path, main_path = self.make_pair(size, size, shift)
        band_gray = multispectral.to_8bit(cv2.imread(band_path, cv2.IMREAD_UNCHANGED))
        main_gray = multispectral.to_8bit(cv2.imread(main_path, cv2.IMREAD_UNCHANGED))
        with contextlib.redirect_stdout(io.StringIO()):
            direct = multispectral.find_features_homography(band_gray, main_gray)
            warp_matrix, dimension, algo = multispectral.compute_homography(band_path, main_path)
        self.assertEqual(algo, "feat")
        self.assertEqual(dimension, size)
        self.assertEqual(warp_matrix.dtype, direct.dtype)
        self.assertEqual(warp_matrix.tobytes(), direct.tobytes())

    def test_resize_match_exact_dimension(self):
        for src_wh, dst_wh in [((160, 120), (640, 480)), ((400, 200), (300, 300)), ((640, 480), (400, 480))]:
            with self.subTest(src=src_wh, dst=dst_wh):
                image = np.zeros((src_wh[1], src_wh[0], 1), dtype=np.uint8)
                resized = multispectral.resize_match(image, dst_wh)
                self.assertEqual((resized.shape[1], resized.shape[0]), dst_wh)


if __name__ == '__main__':
    unittest.main()
