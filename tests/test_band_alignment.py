"""The bands of a multispectral camera land on the primary band.

The tests make their own images. A field with crop rows lies in the plane that
all bands share, and each lens sees it through its own calibration: the steps of
the DJI Mavic 3M image processing guide in their own order, while the engine
follows them backwards.
"""
import contextlib
import io
import os
import tempfile
import unittest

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


def field(seed):
    """Crop rows with plants, gaps and soil, all of it different in each capture"""
    rng = np.random.default_rng(seed)
    h, w = HEIGHT + 2 * MARGIN, WIDTH + 2 * MARGIN
    noise = lambda size: cv2.GaussianBlur(rng.standard_normal((h, w)).astype(np.float32), (0, 0), size) * size
    rows = 0.5 + 0.5 * np.cos(2 * np.pi * np.arange(w, dtype=np.float32) / ROW)
    plants = (noise(12) > -0.25).astype(np.float32)
    image = 0.25 + 0.4 * rows * cv2.GaussianBlur(plants, (0, 0), 1.5) + 0.12 * noise(2.5)
    return np.clip(image, 0.02, 0.98)


def to_shared_plane(points, calibration):
    """Undistort pixels of a raw image, then apply its homography"""
    (fx, fy, cx, cy, *distortion), homography = calibration
    camera = np.array([[fx, 0, WIDTH / 2 + cx], [0, fy, HEIGHT / 2 + cy], [0, 0, 1]])
    points = cv2.undistortPoints(points.reshape(-1, 1, 2).astype(np.float64), camera, np.array(distortion, dtype=np.float64), P=camera)
    return cv2.perspectiveTransform(points, np.array(homography, dtype=np.float64).reshape(3, 3)).reshape(-1, 2)


def pixels():
    return np.dstack(np.meshgrid(np.arange(WIDTH), np.arange(HEIGHT)))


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
                self.assertEqual(multispectral.is_aligned(align, captures, self.images, 1), expected)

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


if __name__ == '__main__':
    unittest.main()
