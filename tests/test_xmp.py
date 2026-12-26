import datetime
import io
import math
import os
import struct
import tempfile
import unittest

import numpy as np
import piexif
from PIL import Image

from modules.geo import GeoEntry
from modules.photo import ODM_Photo, XMP_PREFIX_SIZE, find_xmp_packet, normalize_xmp_tags

START = b'<x:xmpmeta'
END = b'</x:xmpmeta>'

PACKET = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
    b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    b'<rdf:Description xmlns:Camera="http://pix4d.com/camera/1.0/" '
    b'Camera:BandName="Green" Camera:GPSXYAccuracy="0.02"/>'
    b'</rdf:RDF></x:xmpmeta>'
)


def reference(data):
    """Original logic: read everything, then slice."""
    b = io.BytesIO(data).read()
    s = b.find(b'<x:xmpmeta')
    e = b.find(b'</x:xmpmeta')
    return b[s:e + 12] if s < e else None


class CountingReader(io.BytesIO):
    """BytesIO that records how many bytes were handed out."""
    def __init__(self, data):
        super().__init__(data)
        self.bytes_read = 0

    def read(self, size=-1):
        out = super().read(size)
        self.bytes_read += len(out)
        return out


class TestFindXmpPacket(unittest.TestCase):
    def check(self, data, prefix_size):
        got = find_xmp_packet(io.BytesIO(data), prefix_size)
        self.assertEqual(got, reference(data))
        return got

    def test_packet_inside_prefix(self):
        data = b'\xff\xd8' + b'a' * 50 + PACKET + b'b' * 500
        self.assertEqual(self.check(data, 256), PACKET)

    def test_packet_inside_default_prefix(self):
        data = b'\xff\xd8' + b'a' * 50 + PACKET + b'b' * 500
        got = find_xmp_packet(io.BytesIO(data))
        self.assertEqual(got, PACKET)

    def test_packet_after_prefix(self):
        data = b'a' * 300 + PACKET + b'b' * 100
        self.assertEqual(self.check(data, 64), PACKET)

    def test_start_in_prefix_end_after(self):
        data = b'a' * 10 + PACKET + b'b' * 100
        self.assertEqual(self.check(data, 10 + len(START) + 5), PACKET)

    def test_prefix_cuts_end_tag(self):
        data = b'a' * 10 + PACKET + b'b' * 100
        end = data.find(b'</x:xmpmeta')
        for cut in range(end, end + 13):
            with self.subTest(cut=cut):
                self.assertEqual(self.check(data, cut), PACKET)

    def test_prefix_ends_before_final_bracket(self):
        data = b'a' * 10 + PACKET + b'b' * 100
        end = data.find(b'</x:xmpmeta')
        # xmp_end + 12 is one more than the prefix length here
        self.assertEqual(self.check(data, end + 11), PACKET)

    def test_prefix_ends_right_after_packet(self):
        data = b'a' * 10 + PACKET + b'b' * 100
        end = data.find(b'</x:xmpmeta')
        self.assertEqual(self.check(data, end + 12), PACKET)

    def test_no_packet(self):
        data = b'a' * 500
        self.assertIsNone(self.check(data, 64))
        self.assertIsNone(self.check(data, 1024))

    def test_empty_file(self):
        self.assertIsNone(self.check(b'', 64))

    def test_end_tag_without_start_tag(self):
        # The original code returns an odd slice here. Keep that behaviour.
        data = b'a' * 20 + b'</x:xmpmeta>' + b'b' * 20
        got = self.check(data, 64)
        self.assertIsNotNone(got)
        self.check(data, 16)

    def test_end_before_start(self):
        data = b'a' * 20 + b'</x:xmpmeta>' + b'c' * 5 + PACKET + b'b' * 20
        self.check(data, 64)
        self.check(data, 1024)

    def test_start_tag_without_end_tag(self):
        data = b'a' * 20 + START + b' unterminated' + b'b' * 200
        self.assertIsNone(self.check(data, 64))

    def test_file_shorter_than_prefix(self):
        data = b'a' * 5 + PACKET
        self.assertEqual(self.check(data, XMP_PREFIX_SIZE), PACKET)

    def test_file_shorter_than_prefix_truncated_end(self):
        data = b'a' * 5 + PACKET[:-1]
        self.check(data, XMP_PREFIX_SIZE)

    def test_two_packets_returns_first(self):
        data = b'a' * 10 + PACKET + b'b' * 10 + PACKET
        self.assertEqual(self.check(data, 1024), PACKET)
        self.assertEqual(self.check(data, 20), PACKET)

    def test_every_prefix_size(self):
        data = b'xx' + PACKET + b'yy' + b'</x:xmpmeta>'
        for size in range(1, len(data) + 3):
            with self.subTest(prefix_size=size):
                self.check(data, size)

    def test_reads_only_prefix_when_packet_inside(self):
        data = b'a' * 100 + PACKET + b'b' * 10000
        f = CountingReader(data)
        self.assertEqual(find_xmp_packet(f, 1024), PACKET)
        self.assertEqual(f.bytes_read, 1024)

    def test_reads_whole_file_once_when_packet_after_prefix(self):
        data = b'a' * 3000 + PACKET + b'b' * 1000
        f = CountingReader(data)
        self.assertEqual(find_xmp_packet(f, 1024), PACKET)
        self.assertEqual(f.bytes_read, len(data))


class Stub:
    filename = 'stub.jpg'


class TestGetXmp(unittest.TestCase):
    def test_parsed_list(self):
        data = b'\xff\xd8' + b'a' * 100 + PACKET + b'b' * 100
        got = ODM_Photo.get_xmp(Stub(), io.BytesIO(data))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]['@Camera:BandName'], 'Green')
        self.assertEqual(got[0]['@Camera:GPSXYAccuracy'], '0.02')

    def test_parsed_list_from_temp_file(self):
        data = b'\xff\xd8' + b'a' * 100 + PACKET + b'b' * 100
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'x.jpg')
            with open(path, 'wb') as f:
                f.write(data)
            with open(path, 'rb') as f:
                f.seek(0)
                got = ODM_Photo.get_xmp(Stub(), f)
        self.assertEqual(got[0]['@Camera:BandName'], 'Green')

    def test_no_packet_returns_empty_list(self):
        self.assertEqual(ODM_Photo.get_xmp(Stub(), io.BytesIO(b'a' * 100)), [])


XMP_NAMESPACES = (
    'xmlns:drone-dji="http://www.dji.com/drone-dji/1.0/" '
    'xmlns:drone="http://www.dji.com/drone-dji/1.0/" '
    'xmlns:Camera="http://pix4d.com/camera/1.0/" '
    'xmlns:drone-skydio="https://www.skydio.com/drone-skydio/1.0/" '
    'xmlns:drone-parrot="http://www.parrot.com/drone-parrot/1.0/" '
    'xmlns:tiff="http://ns.adobe.com/tiff/1.0/" '
    'xmlns:exifEX="http://cipa.jp/exif/1.0/" '
    'xmlns:aux="http://ns.adobe.com/exif/1.0/aux/"'
)

PHOTO_FIELDS = (
    'camera_make', 'camera_model', 'latitude', 'longitude', 'altitude',
    'relative_altitude', 'band_name', 'band_index', 'vignetting_center',
    'vignetting_polynomial', 'horizontal_irradiance',
    'irradiance_scale_to_si', 'sun_sensor', 'spectral_irradiance',
    'capture_uuid', 'gain', 'gain_adjustment', 'black_level',
    'exposure_time', 'gps_xy_stddev', 'gps_z_stddev', 'speed_x', 'speed_y',
    'speed_z', 'camera_projection', 'yaw', 'pitch', 'roll', 'omega', 'phi',
    'kappa', 'focal_ratio',
)


def build_xmp_packet(*descriptions):
    """Build an XMP packet from (attrs, elements) description pairs."""
    parts = [
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">',
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">',
    ]
    for attrs, elements in descriptions:
        attr_str = ''.join(f' {k}="{v}"' for k, v in attrs.items())
        elem_str = ''.join(f'<{k}>{v}</{k}>' for k, v in elements.items())
        parts.append(
            f'<rdf:Description rdf:about="" {XMP_NAMESPACES}{attr_str}>'
            f'{elem_str}'
            f'</rdf:Description>'
        )
    parts.append('</rdf:RDF></x:xmpmeta>')
    return ''.join(parts)


def make_jpeg_bytes(xmp_xml, exif_dict=None):
    buf = io.BytesIO()
    save_kwargs = {'format': 'JPEG'}
    if exif_dict is not None:
        save_kwargs['exif'] = piexif.dump(exif_dict)
    Image.new('RGB', (16, 16)).save(buf, **save_kwargs)
    jpeg = buf.getvalue()
    payload = b'http://ns.adobe.com/xap/1.0/\x00' + xmp_xml.encode('utf-8')
    segment = b'\xff\xe1' + struct.pack('>H', len(payload) + 2) + payload
    return jpeg[:2] + segment + jpeg[2:]


def load_photo(tmpdir, name, xmp_xml, exif_dict=None):
    path = os.path.join(tmpdir, name)
    with open(path, 'wb') as f:
        f.write(make_jpeg_bytes(xmp_xml, exif_dict))
    return ODM_Photo(path)


def snapshot(photo):
    return {field: getattr(photo, field) for field in PHOTO_FIELDS}


def make_exif(make, model, gps=None):
    exif = {
        '0th': {
            piexif.ImageIFD.Make: make.encode('ascii'),
            piexif.ImageIFD.Model: model.encode('ascii'),
        }
    }
    if gps is not None:
        exif['GPS'] = gps
    return exif


class TestXmpNormalization(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_single_block_attribute_baseline(self):
        xmp = build_xmp_packet((
            {
                'drone-dji:Latitude': '44.0',
                'drone-dji:Longitude': '-121.0',
                'drone-dji:AbsoluteAltitude': '500.0',
                'drone-dji:RelativeAltitude': '50.0',
                'drone-dji:FlightYawDegree': '12.5',
                'drone-dji:GimbalPitchDegree': '-90.0',
                'drone-dji:GimbalRollDegree': '0.0',
                'drone-dji:RtkFlag': '50',
                'drone-dji:RtkStdLon': '0.01',
                'drone-dji:RtkStdLat': '0.02',
                'drone-dji:RtkStdHgt': '0.03',
                'drone-dji:FlightXSpeed': '1.0',
                'drone-dji:FlightYSpeed': '2.0',
                'drone-dji:FlightZSpeed': '0.5',
                'drone-dji:ExposureTime': '2000',
                'drone-dji:CaptureUUID': 'dji-uuid',
                'drone-dji:SensorGain': '1.5',
                'drone-dji:SensorGainAdjustment': '1.1',
            },
            {},
        ))
        photo = load_photo(self.tmpdir.name, 'baseline.jpg', xmp, make_exif('DJI', 'FC6310'))
        self.assertEqual(photo.latitude, 44.0)
        self.assertEqual(photo.longitude, -121.0)
        self.assertEqual(photo.altitude, 500.0)
        self.assertEqual(photo.relative_altitude, 50.0)
        self.assertEqual(photo.yaw, 12.5)
        self.assertEqual(photo.pitch, 0.0)
        self.assertEqual(photo.roll, 0.0)
        self.assertAlmostEqual(photo.gps_xy_stddev, 0.04)
        self.assertAlmostEqual(photo.gps_z_stddev, 0.06)
        self.assertEqual((photo.speed_x, photo.speed_y, photo.speed_z), (1.0, 2.0, 0.5))
        self.assertAlmostEqual(photo.exposure_time, 0.002)
        self.assertEqual(photo.capture_uuid, 'dji-uuid')
        self.assertEqual(photo.gain, 1.5)
        self.assertEqual(photo.gain_adjustment, 1.1)

    def test_normalize_xmp_tags(self):
        cases = [
            ('attributes only', {'@Camera:BandName': 'Green'}, {'Camera:BandName': 'Green'}),
            ('elements only', {'Camera:BandName': 'Green'}, {'Camera:BandName': 'Green'}),
            ('element wins over attribute', {'@Camera:BandName': 'Attr', 'Camera:BandName': 'Elem'}, {'Camera:BandName': 'Elem'}),
            ('element wins regardless of order', {'Camera:BandName': 'Elem', '@Camera:BandName': 'Attr'}, {'Camera:BandName': 'Elem'}),
            ('none element falls back to attribute', {'@Camera:BandName': 'Attr', 'Camera:BandName': None}, {'Camera:BandName': 'Attr'}),
            ('none element before attribute falls back', {'Camera:BandName': None, '@Camera:BandName': 'Attr'}, {'Camera:BandName': 'Attr'}),
        ]
        for label, raw, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(normalize_xmp_tags(raw), expected)

    def test_three_blocks_match_one_block_dji(self):
        tags = {
            'drone-dji:Latitude': '44.0',
            'drone-dji:Longitude': '-121.0',
            'drone-dji:AbsoluteAltitude': '500.0',
            'drone-dji:RelativeAltitude': '50.0',
            'drone-dji:FlightYawDegree': '15.0',
            'drone-dji:GimbalPitchDegree': '-90.0',
            'drone-dji:GimbalRollDegree': '0.0',
            'drone-dji:RtkFlag': '50',
            'drone-dji:RtkStdLon': '0.01',
            'drone-dji:RtkStdLat': '0.02',
            'drone-dji:RtkStdHgt': '0.03',
            'aux:Lens': '8.8mm',
        }
        exif = make_exif('DJI', 'FC6310')
        exif['Exif'] = {
            piexif.ExifIFD.FocalPlaneResolutionUnit: 4,  # mm
            piexif.ExifIFD.FocalPlaneXResolution: (2, 1),
        }
        one = load_photo(
            self.tmpdir.name,
            'dji1.jpg',
            build_xmp_packet((tags, {})),
            exif,
        )
        three = load_photo(
            self.tmpdir.name,
            'dji3.jpg',
            build_xmp_packet(
                (tags, {}),
                ({'Camera:BandName': 'RGB'}, {}),
                ({'drone-dji:RelativeAltitude': '50.0'}, {}),
            ),
            exif,
        )
        self.assertEqual(snapshot(three), snapshot(one))
        self.assertAlmostEqual(three.focal_ratio, 8.8 / 8.0)
        self.assertEqual(three.pitch, 0.0)
        self.assertAlmostEqual(three.gps_xy_stddev, 0.04)
        self.assertAlmostEqual(three.gps_z_stddev, 0.06)

    def test_three_blocks_match_one_block_sensefly(self):
        tags = {
            'Camera:GPSXYAccuracy': '0.05',
            'Camera:GPSZAccuracy': '0.10',
            'Camera:ModelType': 'perspective',
            'Camera:Yaw': '10.0',
            'Camera:Pitch': '0.0',
            'Camera:Roll': '5.0',
        }
        exif = make_exif('senseFly', 'Soda', gps={
            piexif.GPSIFD.GPSLatitudeRef: b'N',
            piexif.GPSIFD.GPSLatitude: ((44, 1), (0, 1), (0, 1)),
            piexif.GPSIFD.GPSLongitudeRef: b'W',
            piexif.GPSIFD.GPSLongitude: ((121, 1), (0, 1), (0, 1)),
        })
        one = load_photo(
            self.tmpdir.name,
            'sf1.jpg',
            build_xmp_packet((tags, {})),
            exif,
        )
        three = load_photo(
            self.tmpdir.name,
            'sf3.jpg',
            build_xmp_packet(
                (tags, {}),
                ({'Camera:BandName': 'RGB'}, {}),
                ({'Camera:ModelType': 'perspective'}, {}),
            ),
            exif,
        )
        two = load_photo(
            self.tmpdir.name,
            'sf2.jpg',
            build_xmp_packet(
                (tags, {}),
                ({'Camera:BandName': 'RGB'}, {}),
            ),
            exif,
        )
        self.assertEqual(snapshot(two), snapshot(one))
        self.assertEqual(snapshot(three), snapshot(one))
        self.assertEqual(two.roll, -5.0)
        self.assertEqual(three.roll, -5.0)
        self.assertAlmostEqual(three.gps_xy_stddev, 0.10)
        self.assertAlmostEqual(three.gps_z_stddev, 0.20)

    def test_make_in_later_block_applies_dji_pitch_offset(self):
        one = load_photo(
            self.tmpdir.name,
            'make1.jpg',
            build_xmp_packet(({
                'tiff:Make': 'DJI',
                'tiff:Model': 'FC6310',
                'drone-dji:FlightYawDegree': '0.0',
                'drone-dji:GimbalPitchDegree': '-90.0',
                'drone-dji:GimbalRollDegree': '0.0',
            }, {})),
        )
        three = load_photo(
            self.tmpdir.name,
            'make3.jpg',
            build_xmp_packet(
                ({
                    'drone-dji:FlightYawDegree': '0.0',
                    'drone-dji:GimbalPitchDegree': '-90.0',
                    'drone-dji:GimbalRollDegree': '0.0',
                }, {}),
                ({'tiff:Make': 'DJI', 'tiff:Model': 'FC6310'}, {}),
                ({'Camera:BandName': 'RGB'}, {}),
            ),
        )
        self.assertEqual(snapshot(three), snapshot(one))
        self.assertEqual(three.pitch, 0.0)

    def test_elements_match_attributes_for_dji_tags(self):
        dji_tags = {
            'drone-dji:CaptureUUID': 'cap-dji-1',
            'drone-dji:SensorGain': '2.5',
            'drone-dji:SensorGainAdjustment': '1.2',
            'drone-dji:Longitude': '-121.315',
            'drone-dji:Latitude': '44.058',
            'drone-dji:AbsoluteAltitude': '2019.845',
            'drone-dji:RelativeAltitude': '60.5',
            'drone-dji:RtkFlag': '50',
            'drone-dji:RtkStdLon': '0.015',
            'drone-dji:RtkStdLat': '0.025',
            'drone-dji:RtkStdHgt': '0.035',
            'drone-dji:FlightXSpeed': '1.5',
            'drone-dji:FlightYSpeed': '-0.5',
            'drone-dji:FlightZSpeed': '0.25',
            'drone-dji:ExposureTime': '1500',
            'drone-dji:FlightYawDegree': '105.0',
            'drone-dji:GimbalPitchDegree': '-80.0',
            'drone-dji:GimbalRollDegree': '1.0',
            'tiff:Make': 'DJI',
            'tiff:Model': 'M3M',
            'aux:Lens': '12.3mm',
        }
        exif = make_exif('DJI', 'M3M')
        # 16 px wide at 2 px/mm gives sensor_width = 8 mm, so focal_ratio = lens_mm / 8
        exif['Exif'] = {
            piexif.ExifIFD.FocalPlaneResolutionUnit: 4,  # mm
            piexif.ExifIFD.FocalPlaneXResolution: (2, 1),
        }
        attr_photo = load_photo(self.tmpdir.name, 'dji_attr.jpg', build_xmp_packet((dji_tags, {})), exif)
        elem_photo = load_photo(self.tmpdir.name, 'dji_elem.jpg', build_xmp_packet(({}, dji_tags)), exif)
        self.assertEqual(snapshot(elem_photo), snapshot(attr_photo))
        self.assertAlmostEqual(elem_photo.focal_ratio, 12.3 / 8.0)
        self.assertEqual(elem_photo.capture_uuid, 'cap-dji-1')
        self.assertEqual(elem_photo.gain, 2.5)
        self.assertEqual(elem_photo.gain_adjustment, 1.2)
        self.assertEqual(elem_photo.longitude, -121.315)
        self.assertEqual(elem_photo.latitude, 44.058)
        self.assertEqual(elem_photo.altitude, 2019.845)
        self.assertEqual(elem_photo.relative_altitude, 60.5)
        self.assertAlmostEqual(elem_photo.gps_xy_stddev, 0.05)
        self.assertAlmostEqual(elem_photo.gps_z_stddev, 0.07)
        self.assertEqual((elem_photo.speed_x, elem_photo.speed_y, elem_photo.speed_z), (1.5, -0.5, 0.25))
        self.assertAlmostEqual(elem_photo.exposure_time, 0.0015)
        self.assertEqual(elem_photo.yaw, 105.0)
        self.assertEqual(elem_photo.pitch, 10.0)
        self.assertEqual(elem_photo.roll, 1.0)
        self.assertEqual(elem_photo.camera_make, 'DJI')
        self.assertEqual(elem_photo.camera_model, 'M3M')

    def test_elements_match_attributes_for_camera_tags(self):
        camera_tags = {
            'Camera:BandName': 'Green',
            'Camera:RigCameraIndex': '2',
            'Camera:VignettingCenter': '640 512',
            'Camera:VignettingPolynomial': '0.1 0.2 0.3',
            'Camera:HorizontalIrradiance': '1.25',
            'Camera:IrradianceScaleToSIUnits': '0.01',
            'Camera:SunSensor': '1200.0',
            'Camera:SpectralIrradiance': '0.85',
            'Camera:ImageUniqueID': 'cam-img-1',
            'Camera:GPSXYAccuracy': '0.02',
            'Camera:GPSZAccuracy': '0.04',
            'Camera:BlackCurrent': '100',
            'Camera:ModelType': 'fisheye',
            'Camera:Yaw': '30.0',
            'Camera:Pitch': '-5.0',
            'Camera:Roll': '2.0',
        }
        attr_photo = load_photo(self.tmpdir.name, 'cam_attr.jpg', build_xmp_packet((camera_tags, {})))
        elem_photo = load_photo(self.tmpdir.name, 'cam_elem.jpg', build_xmp_packet(({}, camera_tags)))
        self.assertEqual(snapshot(elem_photo), snapshot(attr_photo))
        self.assertEqual(elem_photo.band_name, 'Green')
        self.assertEqual(elem_photo.band_index, '2')
        self.assertEqual(elem_photo.vignetting_center, '640 512')
        self.assertEqual(elem_photo.vignetting_polynomial, '0.1 0.2 0.3')
        self.assertEqual(elem_photo.horizontal_irradiance, 1.25)
        self.assertEqual(elem_photo.irradiance_scale_to_si, 0.01)
        self.assertEqual(elem_photo.sun_sensor, 1200.0)
        self.assertEqual(elem_photo.spectral_irradiance, 0.85)
        self.assertEqual(elem_photo.capture_uuid, 'cam-img-1')
        self.assertAlmostEqual(elem_photo.gps_xy_stddev, 0.04)
        self.assertAlmostEqual(elem_photo.gps_z_stddev, 0.08)
        self.assertEqual(elem_photo.black_level, '100')
        self.assertEqual(elem_photo.camera_projection, 'fisheye_opencv')
        self.assertEqual((elem_photo.yaw, elem_photo.pitch, elem_photo.roll), (30.0, -5.0, 2.0))

    def test_elements_match_attributes_for_fallback_camera_tags(self):
        fallback_tags = {
            'Camera:Irradiance': '0.42',
            'Camera:CaptureUUID': 'cam-cap-1',
        }
        attr_photo = load_photo(self.tmpdir.name, 'fb_attr.jpg', build_xmp_packet((fallback_tags, {})))
        elem_photo = load_photo(self.tmpdir.name, 'fb_elem.jpg', build_xmp_packet(({}, fallback_tags)))
        self.assertEqual(snapshot(elem_photo), snapshot(attr_photo))
        self.assertEqual(elem_photo.spectral_irradiance, 0.42)
        self.assertEqual(elem_photo.capture_uuid, 'cam-cap-1')

    def test_exif_gps_keeps_priority_over_dji_xmp_gps_tags(self):
        exif = make_exif('DJI', 'FC6310', gps={
            piexif.GPSIFD.GPSLatitudeRef: b'N',
            piexif.GPSIFD.GPSLatitude: ((44, 1), (0, 1), (0, 1)),
            piexif.GPSIFD.GPSLongitudeRef: b'W',
            piexif.GPSIFD.GPSLongitude: ((121, 1), (0, 1), (0, 1)),
        })
        xmp_gps = {
            'drone-dji:GpsLatitude': '+10.0',
            'drone-dji:GpsLongitude': '+20.0',
        }
        attr_photo = load_photo(self.tmpdir.name, 'gps_attr.jpg', build_xmp_packet((xmp_gps, {})), exif)
        elem_photo = load_photo(self.tmpdir.name, 'gps_elem.jpg', build_xmp_packet(({}, xmp_gps)), exif)
        for photo in (attr_photo, elem_photo):
            self.assertEqual(photo.latitude, 44.0)
            self.assertEqual(photo.longitude, -121.0)

    def test_empty_xmp_exposure_preserves_exif_and_angles(self):
        exif = make_exif('DJI', 'FC6310')
        exif['Exif'] = {
            piexif.ExifIFD.ExposureTime: (1, 100),
        }
        xmp = build_xmp_packet((
            {},
            {
                'drone-dji:ExposureTime': '',
                'drone-dji:FlightYawDegree': '20.0',
                'drone-dji:GimbalPitchDegree': '-90.0',
                'drone-dji:GimbalRollDegree': '0.0',
            },
        ))
        with_exif = load_photo(self.tmpdir.name, 'empty_exp_exif.jpg', xmp, exif)
        self.assertAlmostEqual(with_exif.exposure_time, 0.01)
        self.assertEqual((with_exif.yaw, with_exif.pitch, with_exif.roll), (20.0, 0.0, 0.0))

        without_exif = load_photo(self.tmpdir.name, 'empty_exp_none.jpg', xmp, make_exif('DJI', 'FC6310'))
        self.assertIsNone(without_exif.exposure_time)
        self.assertEqual((without_exif.yaw, without_exif.pitch, without_exif.roll), (20.0, 0.0, 0.0))

    def test_split_rtk_flag_and_deviations_match_one_block(self):
        exif = make_exif('DJI', 'FC6310')
        for flag, expected_xy, expected_z in (('16', None, None), ('50', 0.04, 0.06)):
            with self.subTest(rtk_flag=flag):
                one = load_photo(
                    self.tmpdir.name,
                    f'rtk1_{flag}.jpg',
                    build_xmp_packet(({
                        'drone-dji:RtkFlag': flag,
                        'drone-dji:RtkStdLon': '0.01',
                        'drone-dji:RtkStdLat': '0.02',
                        'drone-dji:RtkStdHgt': '0.03',
                    }, {})),
                    exif,
                )
                three = load_photo(
                    self.tmpdir.name,
                    f'rtk3_{flag}.jpg',
                    build_xmp_packet(
                        ({'drone-dji:RtkFlag': flag}, {}),
                        ({'drone-dji:RtkStdLon': '0.01', 'drone-dji:RtkStdLat': '0.02'}, {}),
                        ({'drone-dji:RtkStdHgt': '0.03'}, {}),
                    ),
                    exif,
                )
                self.assertEqual(snapshot(three), snapshot(one))
                if expected_xy is None:
                    self.assertIsNone(three.gps_xy_stddev)
                    self.assertIsNone(three.gps_z_stddev)
                else:
                    self.assertAlmostEqual(three.gps_xy_stddev, expected_xy)
                    self.assertAlmostEqual(three.gps_z_stddev, expected_z)

    def test_empty_rtk_lon_keeps_camera_gps_accuracy(self):
        exif = make_exif('DJI', 'FC6310')
        xmp = build_xmp_packet(
            ({'Camera:GPSXYAccuracy': '0.5', 'Camera:GPSZAccuracy': '1.0'}, {}),
            ({}, {'drone-dji:RtkStdLon': ''}),
        )
        photo = load_photo(self.tmpdir.name, 'empty_rtk_lon.jpg', xmp, exif)
        self.assertAlmostEqual(photo.gps_xy_stddev, 1.0)
        self.assertAlmostEqual(photo.gps_z_stddev, 2.0)

    def test_exif_positioning_error_sets_accuracy(self):
        # In meters, as a Skydio X10 writes it
        tag = {'exifEX:GPSHPositioningError': '1500/1000'}
        for form, block in (('attributes', (tag, {})), ('elements', ({}, tag))):
            with self.subTest(form=form):
                photo = load_photo(self.tmpdir.name, 'hpe.jpg', build_xmp_packet(block), make_exif('Skydio', 'X10'))
                self.assertEqual(photo.gps_xy_stddev, 3.0)
                self.assertIsNone(photo.gps_z_stddev)
                self.assertEqual(photo.get_gps_dop(), (3.0, 3.0))

    def test_camera_accuracy_wins_over_the_positioning_error(self):
        tags = {'exifEX:GPSHPositioningError': '1.5', 'Camera:GPSXYAccuracy': '0.5'}
        photo = load_photo(self.tmpdir.name, 'both.jpg', build_xmp_packet((tags, {})), make_exif('Skydio', 'X10'))
        self.assertEqual(photo.gps_xy_stddev, 1.0)


class TestCaptureTime(unittest.TestCase):
    NOON = datetime.datetime(2026, 6, 1, 12, tzinfo=datetime.timezone.utc).timestamp() * 1000
    HOUR = 3600 * 1000

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def time(self, **tags):
        exif = make_exif('Example', 'Example')
        exif['Exif'] = {getattr(piexif.ExifIFD, name): value.encode() for name, value in tags.items()}
        return load_photo(self.tmpdir.name, 'time.jpg', build_xmp_packet(({}, {})), exif).utc_time

    def test_fraction_of_a_second(self):
        for digits, milliseconds in (('02', 20), ('2', 200), ('20', 200), ('350675', 350.675), ('000000000', 0),
                                     ('5  ', 500), ('-25', -250), ('', 0), ('  ', 0)):
            with self.subTest(digits=digits):
                self.assertAlmostEqual(self.time(DateTimeOriginal='2026:06:01 12:00:00', SubSecTime=digits),
                                       self.NOON + milliseconds, places=2)

    def test_time_zone_of_the_camera(self):
        for offset, hours in (('+02:00', -2), ('-05:30', 5.5), ('+00:00', 0), ('   :  ', 0), ('', 0)):
            with self.subTest(offset=offset):
                self.assertEqual(self.time(DateTimeOriginal='2026:06:01 12:00:00', OffsetTimeOriginal=offset),
                                 self.NOON + hours * self.HOUR)

    def test_digitized_time_counts_without_an_original_time(self):
        digitized = {'DateTimeDigitized': '2026:06:01 13:00:00', 'OffsetTimeDigitized': '+01:00'}
        self.assertEqual(self.time(**digitized), self.NOON)
        self.assertEqual(self.time(DateTimeOriginal='2026:06:01 12:00:00', **digitized), self.NOON)

    def test_no_capture_time(self):
        self.assertIsNone(self.time())


# One place in each quadrant of the globe, and one at 90 degrees west
PLACES = ((45.0, 9.0), (45.0, -93.0), (-33.0, 151.0), (-23.0, -46.0), (10.0, -90.0))

DOWN = (0.0, 0.0, -1.0)
NORTH = (0.0, 1.0, 0.0)
EAST = (1.0, 0.0, 0.0)
SOUTH = (0.0, -1.0, 0.0)
WEST = (-1.0, 0.0, 0.0)


def camera_axes(photo):
    """
    Return the viewing direction and the direction of the top of the image, as
    east, north, up vectors, from the omega, phi and kappa of a photo.
    """
    o, p, k = (math.radians(a) for a in (photo.omega, photo.phi, photo.kappa))
    rx = np.array([[1, 0, 0], [0, math.cos(o), -math.sin(o)], [0, math.sin(o), math.cos(o)]])
    ry = np.array([[math.cos(p), 0, math.sin(p)], [0, 1, 0], [-math.sin(p), 0, math.cos(p)]])
    rz = np.array([[math.cos(k), -math.sin(k), 0], [math.sin(k), math.cos(k), 0], [0, 0, 1]])
    camera_to_world = rx @ ry @ rz
    return -camera_to_world[:, 2], camera_to_world[:, 1]


def tilted(direction, degrees):
    """Unit vector that looks the given degrees away from straight down, towards direction."""
    t = math.radians(degrees)
    return math.cos(t) * np.array(DOWN) + math.sin(t) * np.array(direction)


class TestCameraAngles(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def photo(self, tags, make='DJI', model='M3M', place=PLACES[0]):
        tags = {'drone-dji:Latitude': place[0], 'drone-dji:Longitude': place[1],
                'drone-dji:AbsoluteAltitude': '300.0', **tags}
        return load_photo(self.tmpdir.name, 'angles.jpg', build_xmp_packet((tags, {})), make_exif(make, model))

    def dji(self, gimbal, flight_yaw=None, **kwargs):
        tags = dict(zip(('drone-dji:GimbalYawDegree', 'drone-dji:GimbalPitchDegree', 'drone-dji:GimbalRollDegree'), gimbal))
        if flight_yaw is not None:
            tags['drone-dji:FlightYawDegree'] = flight_yaw
        return self.photo({k: v for k, v in tags.items() if v is not None}, **kwargs)

    def camera(self, yaw, pitch, roll, make='Example', **kwargs):
        return self.photo({'Camera:Yaw': yaw, 'Camera:Pitch': pitch, 'Camera:Roll': roll}, make=make, **kwargs)

    def skydio(self, yaw, pitch, roll, form='elements', camera={}, place=PLACES[0]):
        values = {'drone-skydio:' + name: value for name, value in (('Roll', roll), ('Pitch', pitch), ('Yaw', yaw))
                  if value is not None}
        tag = 'drone-skydio:CameraOrientationNED'
        if form == 'elements':
            inner = ''.join('<%s>%s</%s>' % (k, v, k) for k, v in values.items())
            tag = '<%s rdf:parseType="Resource">%s</%s>' % (tag, inner, tag)
        else:
            tag = '<%s %s/>' % (tag, ' '.join('%s="%s"' % item for item in values.items()))
        gps = {piexif.GPSIFD.GPSLatitudeRef: b'N', piexif.GPSIFD.GPSLatitude: ((int(place[0]), 1), (0, 1), (0, 1)),
               piexif.GPSIFD.GPSLongitudeRef: b'E', piexif.GPSIFD.GPSLongitude: ((int(place[1]), 1), (0, 1), (0, 1))}
        xmp = build_xmp_packet((camera, {})).replace('</rdf:Description>', tag + '</rdf:Description>')
        return load_photo(self.tmpdir.name, 'skydio.jpg', xmp, make_exif('Skydio', 'Example', gps))

    def check(self, photo, view, top=None, degrees=0.1):
        actual_view, actual_top = camera_axes(photo)
        tolerance = math.radians(degrees)
        np.testing.assert_allclose(actual_view, view, atol=tolerance)
        if top is not None:
            np.testing.assert_allclose(actual_top, top, atol=tolerance)

    def test_nadir_everywhere(self):
        for place in PLACES:
            for yaw, top in ((0, NORTH), (90, EAST), (180, SOUTH), (270, WEST)):
                with self.subTest(place=place, yaw=yaw):
                    self.check(self.camera(yaw, 0, 0, place=place), DOWN, top)
                    self.check(self.dji((yaw, -90, 0), yaw, place=place), DOWN, top)
            with self.subTest(place=place):
                self.assertAlmostEqual(self.camera(0, 0, 0, place=place).kappa, 0, delta=0.1)

    def test_tilted_everywhere(self):
        for place in PLACES:
            for yaw, direction in ((0, NORTH), (90, EAST), (180, SOUTH), (270, WEST)):
                with self.subTest(place=place, yaw=yaw):
                    self.check(self.camera(yaw, 45, 0, place=place), tilted(direction, 45))
                    self.check(self.dji((yaw, -45, 0), yaw, place=place), tilted(direction, 45))

    def test_gimbal_roll_180_looks_down(self):
        # Two consecutive photos of one flight line, as a Mavic 3M wrote them.
        # The images show that the top of both points along the flight, west.
        rolled = self.dji((90.1, -90.0, 180.0), -90.6)
        level = self.dji((-90.6, -89.9, 0.0), -90.9)
        self.check(rolled, DOWN, WEST, degrees=1)
        self.check(level, DOWN, WEST, degrees=1)
        self.assertEqual((rolled.yaw, rolled.pitch, rolled.roll), (90.1, 0.0, 180.0))

    def test_gimbal_roll_turns_around_the_viewing_axis(self):
        for roll in (-90, 0, 90, 180):
            with self.subTest(roll=roll):
                self.check(self.dji((90, -70, roll), 0), tilted(EAST, 20))
        self.check(self.dji((0, -90, 90), 0), DOWN, EAST)

    def test_gimbal_yaw_wins_over_flight_yaw(self):
        for make in ('DJI', 'Hasselblad'):
            with self.subTest(make=make):
                photo = self.dji((90, -45, 0), 0, make=make)
                self.assertEqual((photo.yaw, photo.pitch, photo.roll), (90, 45, 0))
                self.check(photo, tilted(EAST, 45))

    def test_gimbal_tags_split_over_blocks(self):
        place = {'drone-dji:Latitude': '45', 'drone-dji:Longitude': '9', 'drone-dji:FlightYawDegree': '0'}
        xmp = build_xmp_packet(
            (place, {}),
            ({'drone-dji:GimbalYawDegree': '90'}, {}),
            ({'drone-dji:GimbalPitchDegree': '-45', 'drone-dji:GimbalRollDegree': '180'}, {}),
        )
        self.check(load_photo(self.tmpdir.name, 'split.jpg', xmp, make_exif('DJI', 'M3M')), tilted(EAST, 45))

    def test_without_gimbal_yaw_uses_flight_yaw(self):
        # Some small DJI models write 0 for a gimbal yaw that they do not know
        for gimbal_yaw in (None, '+0.00', 'unknown'):
            with self.subTest(gimbal_yaw=gimbal_yaw):
                photo = self.dji((gimbal_yaw, -45, 0), 90)
                self.assertEqual((photo.yaw, photo.pitch, photo.roll), (90, 45, 0))
                self.check(photo, tilted(EAST, 45))

    def test_gimbal_yaw_zero_with_roll_is_a_measurement(self):
        self.check(self.dji((0, -90, 180), 180), DOWN, SOUTH)

    def test_camera_tags_roll_and_sensefly_sign(self):
        # The right side of the camera goes down, so the view turns to the left
        self.check(self.camera(0, 0, 10), tilted(WEST, 10))
        sensefly = self.camera(0, 0, 10, make='senseFly')
        self.assertEqual(sensefly.roll, -10)
        self.check(sensefly, tilted(EAST, 10))

    def test_geo_entry_replaces_gimbal_angles(self):
        photo = self.dji((90.1, -90.0, 180.0), -90.6)
        photo.update_with_geo_entry(GeoEntry('angles.jpg', -93.0, 45.0, 300.0, 90, 45, 0))
        photo.compute_opk()
        self.assertEqual((photo.yaw, photo.pitch, photo.roll), (90, 45, 0))
        self.check(photo, tilted(EAST, 45))
        photo.update_with_geo_entry(GeoEntry('angles.jpg', -93.0, 45.0, 300.0, 0, 0, 10))
        photo.compute_opk()
        self.check(photo, tilted(WEST, 10))

    def test_geo_entry_without_angles_keeps_gimbal_angles(self):
        photo = self.dji((90, -45, 180), 0)
        photo.update_with_geo_entry(GeoEntry('angles.jpg', -93.0, 45.0, 300.0))
        photo.compute_opk()
        self.check(photo, tilted(EAST, 45))

    def test_pitch_is_the_tilt_from_nadir(self):
        # stages/dataset.py makes sky masks for photos with abs(pitch) above 20
        for gimbal_pitch, tilt in ((-90, 0), (-71, 19), (-69, 21), (0, 90)):
            for roll in (0, 180):
                with self.subTest(gimbal_pitch=gimbal_pitch, roll=roll):
                    photo = self.dji((90, gimbal_pitch, roll), 90)
                    self.assertEqual(photo.pitch, tilt)
                    self.check(photo, tilted(EAST, tilt))

    def test_gimbal_angles_all_zero_are_unknown(self):
        # A DJI Mini 2 writes them, next to a real yaw of the aircraft
        for make in ('DJI', 'Hasselblad'):
            for flight_yaw in (None, 90):
                with self.subTest(make=make, flight_yaw=flight_yaw):
                    photo = self.dji(('+0.00', '+0.00', '+0.00'), flight_yaw, make=make)
                    # stages/dataset.py makes sky masks for photos without a pitch
                    self.assertEqual((photo.yaw, photo.pitch, photo.roll), (None, None, None))
                    self.assertFalse(photo.has_opk())
                    self.assertNotIn('opk', photo.to_opensfm_exif(horizon_angles=True))

    def test_angles_near_the_horizon_are_left_out(self):
        for place in PLACES:
            for tilt, looks_at_ground in ((0, True), (84, True), (86, False), (90, False), (120, False), (180, False)):
                photos = {
                    'pitch': self.camera(30, tilt, 0, place=place),
                    'roll': self.camera(30, 0, tilt, place=place),
                    'gimbal': self.dji((30, tilt - 90, 0), 30, place=place),
                    'turned gimbal': self.dji((30, tilt - 90, 180), 30, place=place),
                    'gimbal without yaw': self.dji((None, tilt - 90, 0), 30, place=place),
                }
                for name, photo in photos.items():
                    with self.subTest(place=place, tilt=tilt, angles=name):
                        self.assertEqual('opk' in photo.to_opensfm_exif(), looks_at_ground)
                        self.assertEqual(photo.to_opensfm_exif(horizon_angles=True)['opk'],
                                         {'omega': photo.omega, 'phi': photo.phi, 'kappa': photo.kappa})

    def test_skydio_orientation(self):
        for form in ('elements', 'attributes'):
            for yaw, direction in ((0, NORTH), (90, EAST), (180, SOUTH), (270, WEST)):
                with self.subTest(form=form, yaw=yaw):
                    photo = self.skydio(yaw, -45, 0, form)
                    self.assertEqual((photo.yaw, photo.pitch, photo.roll), (yaw, 45, 0))
                    self.check(photo, tilted(direction, 45))
                    self.check(self.skydio(yaw, -90, 0, form), DOWN, direction)
                    # The roll turns the camera around its viewing axis
                    self.check(self.skydio(yaw, -45, 90, form), tilted(direction, 45))

    def test_skydio_orientation_equals_the_camera_tags(self):
        # The two sets of angles that one photo of a Skydio X10 carries
        camera = self.camera(241.662, 0.496, -0.965)
        for form in ('elements', 'attributes'):
            photo = self.skydio(304.465, -88.916, -62.799, form)
            for angle in ('omega', 'phi', 'kappa'):
                with self.subTest(form=form, angle=angle):
                    self.assertAlmostEqual(getattr(photo, angle), getattr(camera, angle), delta=0.002)

    def test_camera_tags_win_over_the_skydio_orientation(self):
        tags = {'Camera:Yaw': 90, 'Camera:Pitch': 45, 'Camera:Roll': 0}
        photo = self.skydio(180, -80, 90, camera=tags)
        self.assertEqual((photo.yaw, photo.pitch, photo.roll), (90, 45, 0))
        self.check(photo, tilted(EAST, 45))

    def test_unusable_skydio_orientation_gives_no_angles(self):
        for form in ('elements', 'attributes'):
            for angles in ((None, -45, 0), (90, None, 0), (90, -45, None), (90, '', 0), (90, 'unknown', 0),
                           (90, 'nan', 0), (None, None, None)):
                with self.subTest(form=form, angles=angles):
                    photo = self.skydio(*angles, form)
                    self.assertEqual((photo.yaw, photo.pitch, photo.roll), (None, None, None))
                    self.assertFalse(photo.has_opk())
                    self.assertEqual((photo.latitude, photo.longitude), PLACES[0])

    def parrot(self, yaw, pitch, roll, form='elements', other={}, place=PLACES[0]):
        # The aircraft leans and points elsewhere than its camera
        values = {'DroneYawDegree': 200, 'DronePitchDegree': 7, 'DroneRollDegree': -5,
                  'CameraYawDegree': yaw, 'CameraPitchDegree': pitch, 'CameraRollDegree': roll}
        tags = {'drone-parrot:' + name: value for name, value in values.items() if value is not None}
        gps = {piexif.GPSIFD.GPSLatitudeRef: b'N', piexif.GPSIFD.GPSLatitude: ((int(place[0]), 1), (0, 1), (0, 1)),
               piexif.GPSIFD.GPSLongitudeRef: b'E', piexif.GPSIFD.GPSLongitude: ((int(place[1]), 1), (0, 1), (0, 1))}
        xmp = build_xmp_packet((other, tags) if form == 'elements' else ({**other, **tags}, {}))
        return load_photo(self.tmpdir.name, 'parrot.jpg', xmp, make_exif('Parrot', 'Anafi', gps))

    def test_parrot_camera_angles(self):
        for form in ('elements', 'attributes'):
            for yaw, direction in ((0, NORTH), (90, EAST), (180, SOUTH), (-90, WEST)):
                with self.subTest(form=form, yaw=yaw):
                    photo = self.parrot(yaw, -45, 0, form)
                    self.assertEqual((photo.yaw, photo.pitch, photo.roll), (yaw, 45, 0))
                    self.check(photo, tilted(direction, 45))
                    self.check(self.parrot(yaw, -90, 0, form), DOWN, direction)
                    self.assertNotIn('opk', self.parrot(yaw, 6, 0, form).to_opensfm_exif())

    def test_parrot_angles_equal_the_camera_tags(self):
        # The two sets of angles that one photo of a Parrot Anafi carries
        camera = self.camera(165.758133, 71.465734, 0.004861)
        for form in ('elements', 'attributes'):
            photo = self.parrot(165.758133, -18.534266, 0.004861, form)
            for angle in ('omega', 'phi', 'kappa'):
                with self.subTest(form=form, angle=angle):
                    self.assertAlmostEqual(getattr(photo, angle), getattr(camera, angle), delta=0.02)

    def test_camera_tags_win_over_the_parrot_angles(self):
        # A Parrot Sequoia writes the Camera tags
        photo = self.parrot(180, -80, 90, other={'Camera:Yaw': 90, 'Camera:Pitch': 45, 'Camera:Roll': 0})
        self.assertEqual((photo.yaw, photo.pitch, photo.roll), (90, 45, 0))
        self.check(photo, tilted(EAST, 45))

    def test_unusable_parrot_angles_give_no_angles(self):
        for form in ('elements', 'attributes'):
            for angles in ((None, -45, 0), (90, None, 0), (90, -45, None), (90, '', 0), (90, 'unknown', 0),
                           (90, 'nan', 0), (None, None, None)):
                with self.subTest(form=form, angles=angles):
                    photo = self.parrot(*angles, form)
                    self.assertEqual((photo.yaw, photo.pitch, photo.roll), (None, None, None))
                    self.assertFalse(photo.has_opk())
                    self.assertEqual((photo.latitude, photo.longitude), PLACES[0])

    def autel(self, prefix='drone:', make='Autel Robotics', place=PLACES[0], **changes):
        # The tags of a photo of an Autel XT705 with firmware V0.3.0.0
        tags = {'AbsoluteAltitude': '+513.00', 'RelativeAltitude': '+49.98', 'GimbalRollDegree': '-0.01',
                'GimbalYawDegree': '-149.39', 'GimbalPitchDegree': '-79.97', 'FlightRollDegree': '-0.00',
                'FlightYawDegree': '-148.96', 'FlightPitchDegree': '-13.13', 'FlightXSpeed': '-1.89',
                'FlightYSpeed': '-1.07', 'FlightZSpeed': '+0.01', 'RtkFlag': '50', 'RtkStdLon': '0.01370',
                'RtkStdLat': '0.01439', 'RtkStdHgt': '0.02969', **changes}
        gps = {piexif.GPSIFD.GPSLatitudeRef: b'N', piexif.GPSIFD.GPSLatitude: ((int(place[0]), 1), (0, 1), (0, 1)),
               piexif.GPSIFD.GPSLongitudeRef: b'E', piexif.GPSIFD.GPSLongitude: ((int(place[1]), 1), (0, 1), (0, 1))}
        xmp = build_xmp_packet(({prefix + name: value for name, value in tags.items()}, {}))
        return load_photo(self.tmpdir.name, 'autel.jpg', xmp, make_exif(make, 'XT705', gps))

    def test_early_autel_tags_are_dji_tags(self):
        photo = self.autel()
        self.assertEqual((photo.yaw, photo.roll), (-149.39, -0.01))
        self.assertAlmostEqual(photo.pitch, 10.03)
        self.assertEqual((photo.altitude, photo.relative_altitude), (513.0, 49.98))
        self.assertEqual((photo.speed_x, photo.speed_y, photo.speed_z), (-1.89, -1.07, 0.01))
        self.assertAlmostEqual(photo.gps_xy_stddev, 2 * 0.01439)
        self.assertAlmostEqual(photo.gps_z_stddev, 2 * 0.02969)

        dji = snapshot(self.autel('drone-dji:', 'DJI'))
        self.assertEqual({**snapshot(photo), 'camera_make': 'DJI'}, dji)

    def test_early_autel_camera_angles(self):
        for yaw, direction in ((0, NORTH), (90, EAST), (180, SOUTH), (-90, WEST)):
            with self.subTest(yaw=yaw):
                angles = {'GimbalYawDegree': yaw, 'GimbalPitchDegree': -45, 'GimbalRollDegree': 0, 'FlightYawDegree': yaw}
                self.check(self.autel(**angles), tilted(direction, 45))


if __name__ == '__main__':
    unittest.main()
