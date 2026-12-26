"""
Which photos count as a panorama of the whole sphere, by their own metadata,
and what a job makes of them. The photos are small images with the tags that
360 degree cameras write.
"""
import io
import os
import struct
import tempfile
import unittest
from unittest import mock

from PIL import Image

from modules.photo import ODM_Photo
from opensfm import pygeometry
from opensfm.dataset import DataSet
from test_photos_without_position import PhotosTestCase
from test_xmp import build_xmp_packet

GPANO = 'xmlns:GPano="http://ns.google.com/photos/1.0/panorama/" '


def panorama_tags(covered=(5888, 2944), full=(5888, 2944), projection='equirectangular'):
    tags = {'GPano:ProjectionType': projection}
    for name, size in (('GPano:CroppedAreaImage%sPixels', covered), ('GPano:FullPano%sPixels', full)):
        if size is not None:
            tags.update({name % 'Width': size[0], name % 'Height': size[1]})
    return tags


def write_photo(folder, name, tags=None, size=(64, 32), form='attributes'):
    """Write a JPEG of the given size with the given XMP tags, return its path"""
    tags = tags or {}
    xmp = build_xmp_packet((tags, {}) if form == 'attributes' else ({}, tags))
    payload = b'http://ns.adobe.com/xap/1.0/\x00' + xmp.replace('<rdf:Description ', '<rdf:Description ' + GPANO).encode()
    buffer = io.BytesIO()
    Image.new('RGB', size).save(buffer, format='JPEG')
    jpeg = buffer.getvalue()
    path = os.path.join(folder, name)
    with open(path, 'wb') as f:
        f.write(jpeg[:2] + b'\xff\xe1' + struct.pack('>H', len(payload) + 2) + payload + jpeg[2:])
    return path


class TestPanoramaTags(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmpdir = tmpdir.name

    def lens(self, tags=None, **kwargs):
        return ODM_Photo(write_photo(self.tmpdir, 'a.jpg', tags, **kwargs)).camera_projection

    def test_whole_sphere(self):
        for form in ('attributes', 'elements'):
            with self.subTest(form=form):
                self.assertEqual(self.lens(panorama_tags(), form=form), 'spherical')
        for name, tags in (('no sizes', panorama_tags(None, None)),
                           ('capital letters', panorama_tags(projection='Equirectangular')),
                           ('lens of the camera also named', {**panorama_tags(), 'Camera:ModelType': 'perspective'})):
            with self.subTest(name):
                self.assertEqual(self.lens(tags), 'spherical')

    def test_reduced_copy(self):
        # The tags keep the size of the original
        self.assertEqual(self.lens(panorama_tags(), size=(101, 50)), 'spherical')

    def test_other_photos_keep_their_lens(self):
        for name, tags, size in (
            ('no tags', None, (64, 32)),
            ('part of the width', panorama_tags(covered=(2944, 2944)), (64, 64)),
            ('part of the width, twice as wide as high', panorama_tags(covered=(2944, 1472)), (64, 32)),
            ('part of the height', panorama_tags(covered=(5888, 1200)), (64, 13)),
            ('cropped after the shot', panorama_tags(), (64, 48)),
            ('covered part not named', panorama_tags(covered=None), (64, 32)),
            ('cylinder', panorama_tags(projection='cylindrical'), (64, 32)),
        ):
            with self.subTest(name):
                self.assertEqual(self.lens(tags, size=size), 'brown')
                self.assertEqual(self.lens({**(tags or {}), 'Camera:ModelType': 'perspective'}, size=size), 'perspective')


class TestPanoramaJob(PhotosTestCase):
    def cameras(self, tags, *options):
        """The camera models of the OpenSfM project, and the width of the views that the undistortion cuts"""
        self.new_project()
        for name in ('a.jpg', 'b.jpg'):
            write_photo(self.images, name, tags)
        _, octx = self.set_up_opensfm(*options)
        models = DataSet(octx.opensfm_project_path).load_camera_models()
        return sorted((c.projection_type, c.width, c.height) for c in models.values()), octx.panorama_view_width(4096)

    def test_panorama_is_undistorted_as_with_the_option(self):
        by_metadata = self.cameras(panorama_tags())
        self.assertTrue(pygeometry.Camera.is_panorama(by_metadata[0][0][0]))
        self.assertEqual(by_metadata[1], 64 // 4)
        self.assertEqual(by_metadata, self.cameras(None, '--camera-lens', 'spherical'))
        self.assertEqual(self.cameras(None), ([('brown', 64, 32)], None))

    def test_the_option_wins(self):
        for lens in ('brown', 'perspective', 'fisheye'):
            with self.subTest(lens=lens):
                self.assertEqual(self.cameras(panorama_tags(), '--camera-lens', lens), ([(lens, 64, 32)], None))

    def sky_images(self, tags, *options):
        """The number of images that --sky-removal makes a mask for"""
        self.new_project()
        # Looks straight down, by the angles of the gimbal
        gimbal = {'drone-dji:GimbalYawDegree': 90, 'drone-dji:GimbalPitchDegree': -90, 'drone-dji:GimbalRollDegree': 0}
        write_photo(self.images, 'a.jpg', {'tiff:Make': 'DJI', **gimbal, **tags})
        with mock.patch('stages.dataset.ai.get_model', return_value=None) as get_model:
            self.load(self.args('--sky-removal', *options))
        return get_model.call_count

    def test_sky_is_removed_from_a_panorama_that_looks_down(self):
        self.assertEqual(self.sky_images({}), 0)
        self.assertEqual(self.sky_images({}, '--camera-lens', 'spherical'), 1)
        self.assertEqual(self.sky_images(panorama_tags()), 1)
        self.assertEqual(self.sky_images(panorama_tags(), '--camera-lens', 'brown'), 0)


if __name__ == '__main__':
    unittest.main()
