import io
import logging
import math
import re
import os
import struct

import exifread
import numpy as np
from six import string_types
from datetime import datetime, timedelta, timezone

from modules import log
from modules.rollingshutter import get_rolling_shutter_readout
import xmltodict as x2d
from modules import get_image_size
from xml.parsers.expat import ExpatError
from opensfm.sensors import sensor_data
from opensfm.geo import opk_from_ypr

# XMP packets sit near the start of the file, so read this much first
XMP_PREFIX_SIZE = 1024 * 1024

# In degrees. A camera that looks less far down meets the ground more than 11
# flight heights away, or never
MIN_ANGLE_BELOW_HORIZON = 5

projections = ['perspective', 'fisheye', 'fisheye_opencv', 'brown', 'dual', 'equirectangular', 'spherical']


def default_gps_dop(gps_accuracy):
    """Return the horizontal and the vertical accuracy of a photo for which none is known"""
    return (gps_accuracy, gps_accuracy * 3)

def sanitize_band_name(name):
    """Keep only ASCII letters and digits in a band name used in folder paths."""
    return re.sub('[^A-Za-z0-9]+', '', name)

def find_xmp_packet(file, prefix_size=XMP_PREFIX_SIZE):
    """
    Return the raw bytes of the first XMP packet in a binary file, or None.
    Reads only the first prefix_size bytes when the whole packet is in them.
    """
    head = file.read(prefix_size)
    xmp_start = head.find(b'<x:xmpmeta')
    xmp_end = head.find(b'</x:xmpmeta')

    if xmp_start != -1 and xmp_start < xmp_end and xmp_end + 12 <= len(head):
        return head[xmp_start:xmp_end + 12]

    # Packet missing or cut by the prefix: read the rest and search it all
    img_bytes = head + file.read()
    xmp_start = img_bytes.find(b'<x:xmpmeta')
    xmp_end = img_bytes.find(b'</x:xmpmeta')

    if xmp_start < xmp_end:
        return img_bytes[xmp_start:xmp_end + 12]
    return None

def normalize_xmp_tags(xtags):
    """Return a copy of one XMP block dict with leading '@' removed from keys.

    xmltodict prefixes XML attributes with '@' and leaves child elements bare.
    When both appear in one block, the non-None element value wins.
    """
    normalized = {}
    for key, value in xtags.items():
        name = key[1:] if key.startswith('@') else key
        if name not in normalized or (value is not None and (normalized[name] is None or not key.startswith('@'))):
            normalized[name] = value
    return normalized

def rename_autel_tags(xtags):
    """
    Return a copy of one XMP block dict with drone-dji in place of the prefix drone.

    Early firmware of the Autel XT705 writes the DJI tags under that prefix.
    """
    return {re.sub('^drone:', 'drone-dji:', name): value for name, value in xtags.items()}

# The signature box that opens a JPEG XL container (ISO/IEC 18181-2)
JXL_SIGNATURE = b'\x00\x00\x00\x0cJXL \r\n\x87\n'

def find_jxl_exif(file):
    """
    Return the TIFF block held by the Exif box of a JPEG XL container, or None.
    None is also returned for files that are not JPEG XL containers, so the
    caller can fall back to reading the file itself. Exif boxes compressed
    with Brotli (brob) are not handled.
    """
    file.seek(0)
    if file.read(len(JXL_SIGNATURE)) != JXL_SIGNATURE:
        return None

    # The container is a sequence of ISO BMFF boxes: a 4 byte big endian size
    # that counts the header, a 4 byte type, then the payload. A size of 1
    # means an 8 byte size follows the type. A size of 0 means "to the end".
    while True:
        header = file.read(8)
        if len(header) < 8:
            return None
        size, box_type = struct.unpack('>I4s', header)
        header_size = 8
        if size == 1:
            large = file.read(8)
            if len(large) < 8:
                return None
            size, = struct.unpack('>Q', large)
            header_size = 16

        if box_type == b'Exif':
            payload = file.read(size - header_size) if size else file.read()
            if len(payload) < 4:
                return None
            # The payload opens with the offset of the TIFF header, counted
            # from the end of that 4 byte field
            tiff_offset, = struct.unpack('>I', payload[:4])
            if 4 + tiff_offset >= len(payload):
                return None
            return payload[4 + tiff_offset:]

        if size == 0 or size < header_size:
            return None
        file.seek(size - header_size, 1)

def read_exif_tags(file):
    """
    Return the exifread tags of an open image file.
    ODMExifRead does not recognise the JPEG XL container and returns no tags
    for it, so for those files the TIFF block of the Exif box is parsed
    instead of the file.
    """
    exif = find_jxl_exif(file)
    if exif is not None:
        file = io.BytesIO(exif)
    return exifread.process_file(file, details=True, extract_thumbnail=False)

def find_mean_utc_time(photos):
    utc_times = []
    for p in photos: 
        if p.utc_time is not None:
            utc_times.append(p.utc_time / 1000.0)
    if len(utc_times) == 0:
        return None
    
    return np.mean(utc_times)


def find_largest_photo_dims(photos):
    max_mp = 0
    max_dims = None

    for p in photos:
        if p.width is None or p.height is None:
            continue
        mp = p.width * p.height
        if mp > max_mp:
            max_mp = mp
            max_dims = (p.width, p.height)
        
    return max_dims

def find_largest_photo_dim(photos):
    max_dim = 0
    for p in photos:
        if p.width is None:
            continue
        max_dim = max(max_dim, max(p.width, p.height))
        
    return max_dim

def find_largest_photo(photos):
    max_p = None
    max_area = 0
    for p in photos:
        if p.width is None:
            continue
        area = p.width * p.height

        if area > max_area:
            max_area = area
            max_p = p

    return max_p

def get_mm_per_unit(resolution_unit):
    """Length of a resolution unit in millimeters.

    Uses the values from the EXIF specs in
    https://www.sno.phy.queensu.ca/~phil/exiftool/TagNames/EXIF.html

    Args:
        resolution_unit: the resolution unit value given in the EXIF
    """
    if resolution_unit == 2:  # inch
        return 25.4
    elif resolution_unit == 3:  # cm
        return 10
    elif resolution_unit == 4:  # mm
        return 1
    elif resolution_unit == 5:  # um
        return 0.001
    else:
        log.WARNING("Unknown EXIF resolution unit value: {}".format(resolution_unit))
        return None

class PhotoCorruptedException(Exception):
    pass

class PhotoUnsupportedException(Exception):
    pass

class GPSRefMock:
    def __init__(self, ref):
        self.values = [ref]


class ODM_Photo:
    """ODMPhoto - a class for ODMPhotos"""

    def __init__(self, path_file):
        self.filename = os.path.basename(path_file)
        self.mask = None
        
        # Standard tags (virtually all photos have these)
        self.width = None
        self.height = None
        self.camera_make = ''
        self.camera_model = ''
        self.orientation = 1

        # Geo tags
        self.latitude = None
        self.longitude = None
        self.altitude = None
        self.relative_altitude = None

        # Multi-band fields
        self.band_name = 'RGB'
        self.band_index = 0
        self.capture_uuid = None

        # Multi-spectral fields
        self.fnumber = None
        self.radiometric_calibration = None
        self.black_level = None
        self.gain = None
        self.gain_adjustment = None

        # Capture info
        self.exposure_time = None
        self.iso_speed = None
        self.bits_per_sample = None
        self.vignetting_center = None
        self.vignetting_polynomial = None
        self.spectral_irradiance = None
        self.horizontal_irradiance = None
        self.irradiance_scale_to_si = None
        self.utc_time = None

        # Factory calibration of the lens (DJI)
        self.dewarp_data = None
        self.calibrated_hmatrix = None
        self.optical_center_x = None
        self.optical_center_y = None

        # Camera angles in degrees, against the local north and vertical
        # Yaw: 0 --> top of image points north, 90 --> east, 270 --> west
        # Pitch: 0 --> nadir camera, 90 --> camera looks at the horizon,
        #        towards the yaw
        # Roll: 0 --> level, 10 --> right side of the camera 10 degrees down,
        #       so the view turns to the left
        self.yaw = None
        self.pitch = None
        self.roll = None
        # True when the angles are those of a gimbal, as DJI, Autel, Skydio and
        # Parrot drones write them. The roll then turns the camera around its
        # viewing axis, clockwise seen from behind it, and leaves the viewing
        # direction as it is
        self.gimbal_angles = False
        # OPK angles, computed from the camera angles and the position
        self.omega = None
        self.phi = None
        self.kappa = None

        # DLS
        self.sun_sensor = None
        self.dls_yaw = None
        self.dls_pitch = None
        self.dls_roll = None

        # Aircraft speed
        self.speed_x = None
        self.speed_y = None
        self.speed_z = None

        # Original image width/height at capture time (before possible resizes)
        self.exif_width = None
        self.exif_height = None

        # self.center_wavelength = None
        # self.bandwidth = None

        # RTK
        self.gps_xy_stddev = None # Dilution of Precision X/Y
        self.gps_z_stddev = None # Dilution of Precision Z

        # Misc SFM
        self.camera_projection = 'brown'
        self.focal_ratio = 0.85

        # parse values from metadata
        self.parse_exif_values(path_file)

    def __str__(self):
        return '{} | camera: {} {} | dimensions: {} x {} | lat: {} | lon: {} | alt: {} | band: {} ({})'.format(
                            self.filename, self.camera_make, self.camera_model, self.width, self.height, 
                            self.latitude, self.longitude, self.altitude, self.band_name, self.band_index)

    def set_mask(self, mask):
        self.mask = mask

    def update_with_geo_entry(self, geo_entry, gps_accuracy=10.0):
        """
        Take the position, and what else the entry gives, from a geolocation file.

        When the entry gives one of the two accuracies, the other one comes from
        the metadata of the photo, or from the default for gps_accuracy.
        """
        self.latitude = geo_entry.y
        self.longitude = geo_entry.x
        self.altitude = geo_entry.z
        if geo_entry.yaw is not None and geo_entry.pitch is not None and geo_entry.roll is not None:
            self.yaw = geo_entry.yaw 
            self.pitch = geo_entry.pitch
            self.roll = geo_entry.roll
            self.gimbal_angles = False
            self.dls_yaw = geo_entry.yaw
            self.dls_pitch = geo_entry.pitch
            self.dls_roll = geo_entry.roll

        def own_or(own, default):
            return own if own is not None and 0 < own < math.inf else default

        xy, z = geo_entry.horizontal_accuracy, geo_entry.vertical_accuracy
        default_xy, default_z = default_gps_dop(gps_accuracy)
        if xy is None and z is not None and z > 0:
            xy = own_or(self.gps_xy_stddev, default_xy)
        elif z is None and xy is not None and xy > 0:
            z = own_or(self.gps_z_stddev, default_z)
        self.gps_xy_stddev = xy
        self.gps_z_stddev = z
        self.drop_position_without_fix()

    def drop_position_without_fix(self):
        """
        Remove a position at exactly latitude 0, longitude 0.

        A camera without a GPS fix often writes it.
        """
        if self.latitude == 0 and self.longitude == 0:
            log.WARNING("%s has no GPS fix (latitude 0, longitude 0), it counts as a photo without a position" % self.filename)
            self.latitude = self.longitude = None
            self.omega = self.phi = self.kappa = None

    def parse_exif_values(self, _path_file):
        # Disable exifread log
        logging.getLogger('exifread').setLevel(logging.CRITICAL)

        try:
            self.width, self.height = get_image_size.get_image_size(_path_file)
        except (get_image_size.UnsupportedBandCountError, get_image_size.NotATiffError) as e:
            raise PhotoUnsupportedException(str(e))
        except Exception as e:
            raise PhotoCorruptedException(str(e))

        tags = {}
        merged_xtags = {}

        with open(_path_file, 'rb') as f:
            tags = read_exif_tags(f)
            try:
                if 'Image Make' in tags:
                    try:
                        self.camera_make = tags['Image Make'].values
                        self.camera_make = self.camera_make.strip()
                    except UnicodeDecodeError:
                        log.WARNING("EXIF Image Make might be corrupted")
                        self.camera_make = "unknown"
                if 'Image Model' in tags:
                    try:
                        self.camera_model = tags['Image Model'].values
                        self.camera_model = self.camera_model.strip()
                    except UnicodeDecodeError:
                        log.WARNING("EXIF Image Model might be corrupted")
                        self.camera_model = "unknown"
                if 'GPS GPSAltitude' in tags:
                    self.altitude = self.float_value(tags['GPS GPSAltitude'])
                    if 'GPS GPSAltitudeRef' in tags and self.int_value(tags['GPS GPSAltitudeRef']) is not None and self.int_value(tags['GPS GPSAltitudeRef']) > 0:
                        self.altitude *= -1
                if 'GPS GPSLatitude' in tags and 'GPS GPSLatitudeRef' in tags:
                    self.latitude = self.dms_to_decimal(tags['GPS GPSLatitude'], tags['GPS GPSLatitudeRef'])
                elif 'GPS GPSLatitude' in tags:
                    log.WARNING("GPS position for %s might be incorrect, GPSLatitudeRef tag is missing (assuming N)" % self.filename)
                    self.latitude = self.dms_to_decimal(tags['GPS GPSLatitude'], GPSRefMock('N'))
                if 'GPS GPSLongitude' in tags and 'GPS GPSLongitudeRef' in tags:
                    self.longitude = self.dms_to_decimal(tags['GPS GPSLongitude'], tags['GPS GPSLongitudeRef'])
                elif 'GPS GPSLongitude' in tags:
                    log.WARNING("GPS position for %s might be incorrect, GPSLongitudeRef tag is missing (assuming E)" % self.filename)
                    self.longitude = self.dms_to_decimal(tags['GPS GPSLongitude'], GPSRefMock('E'))
                if 'Image Orientation' in tags:
                    self.orientation = self.int_value(tags['Image Orientation'])
            except (IndexError, ValueError) as e:
                log.WARNING("Cannot read basic EXIF tags for %s: %s" % (self.filename, str(e)))

            try:
                if 'Image Tag 0xC61A' in tags:
                    self.black_level = self.list_values(tags['Image Tag 0xC61A'])
                elif 'BlackLevel' in tags:
                    self.black_level = self.list_values(tags['BlackLevel'])
                elif 'Image BlackLevel' in tags:
                    self.black_level = self.list_values(tags['Image BlackLevel'])

                if 'EXIF ExposureTime' in tags:
                    self.exposure_time = self.float_value(tags['EXIF ExposureTime'])

                if 'EXIF FNumber' in tags:
                    self.fnumber = self.float_value(tags['EXIF FNumber'])
                
                if 'EXIF ISOSpeed' in tags:
                    self.iso_speed = self.int_value(tags['EXIF ISOSpeed'])
                elif 'EXIF PhotographicSensitivity' in tags:
                    self.iso_speed = self.int_value(tags['EXIF PhotographicSensitivity'])
                elif 'EXIF ISOSpeedRatings' in tags:
                    self.iso_speed = self.int_value(tags['EXIF ISOSpeedRatings'])
                
                if 'Image BitsPerSample' in tags:
                    self.bits_per_sample = self.int_value(tags['Image BitsPerSample'])

                self.read_capture_time(tags)

                if 'MakerNote SpeedX' in tags and \
                    'MakerNote SpeedY' in tags and \
                    'MakerNote SpeedZ' in tags:
                    self.speed_x = self.float_value(tags['MakerNote SpeedX'])
                    self.speed_y = self.float_value(tags['MakerNote SpeedY'])
                    self.speed_z = self.float_value(tags['MakerNote SpeedZ'])

                if 'EXIF ExifImageWidth' in tags and \
                   'EXIF ExifImageLength' in tags:
                   self.exif_width = self.int_value(tags['EXIF ExifImageWidth'])
                   self.exif_height = self.int_value(tags['EXIF ExifImageLength'])
                
            except Exception as e:
                log.WARNING("Cannot read extended EXIF tags for %s: %s" % (self.filename, str(e)))

            # Extract XMP tags
            f.seek(0)
            xmp = self.get_xmp(f)
            autel_tags = False

            for raw_xtags in xmp:
                try:
                    xtags = normalize_xmp_tags(raw_xtags)
                    autel_tags = autel_tags or 'drone:GimbalPitchDegree' in xtags
                    xtags = rename_autel_tags(xtags)
                    for key, value in xtags.items():
                        if key not in merged_xtags or value is not None:
                            merged_xtags[key] = value

                    band_name = self.get_xmp_tag(xtags, ['Camera:BandName', 'FLIR:BandName'])
                    if band_name is not None:
                        self.band_name = band_name.replace(" ", "")

                    self.set_attr_from_xmp_tag('band_index', xtags, [
                        'DLS:SensorId', # Micasense RedEdge
                        'Camera:RigCameraIndex', # Parrot Sequoia, Sentera 21244-00_3.2MP-GS-0001, MicaSense Altum
                    ])

                    self.set_attr_from_xmp_tag('radiometric_calibration', xtags, [
                        'MicaSense:RadiometricCalibration',
                    ])

                    self.set_attr_from_xmp_tag('vignetting_center', xtags, [
                        'Camera:VignettingCenter',
                        'Sentera:VignettingCenter',
                    ])

                    self.set_attr_from_xmp_tag('vignetting_polynomial', xtags, [
                        'Camera:VignettingPolynomial',
                        'Sentera:VignettingPolynomial',
                    ])
                    
                    self.set_attr_from_xmp_tag('horizontal_irradiance', xtags, [
                        'Camera:HorizontalIrradiance',
                        'DLS:HorizontalIrradiance',
                    ], float)

                    self.set_attr_from_xmp_tag('irradiance_scale_to_si', xtags, [
                        'Camera:IrradianceScaleToSIUnits'
                    ], float)

                    self.set_attr_from_xmp_tag('sun_sensor', xtags, [
                        'Camera:SunSensor',
                    ], float)

                    self.set_attr_from_xmp_tag('spectral_irradiance', xtags, [
                        'Camera:SpectralIrradiance',
                        'Camera:Irradiance',
                    ], float)

                    self.set_attr_from_xmp_tag('capture_uuid', xtags, [
                        'drone-dji:CaptureUUID', # DJI
                        'MicaSense:CaptureId', # MicaSense Altum
                        'Camera:ImageUniqueID', # sentera 6x
                        'Camera:CaptureUUID', # Parrot Sequoia
                    ])

                    self.set_attr_from_xmp_tag('gain', xtags, [
                        'drone-dji:SensorGain'
                    ], float)

                    self.set_attr_from_xmp_tag('gain_adjustment', xtags, [
                        'drone-dji:SensorGainAdjustment'
                    ], float)

                    self.set_attr_from_xmp_tag('dewarp_data', xtags, [
                        'drone-dji:DewarpData'
                    ])

                    self.set_attr_from_xmp_tag('calibrated_hmatrix', xtags, [
                        'drone-dji:CalibratedHMatrix'
                    ])

                    self.set_attr_from_xmp_tag('optical_center_x', xtags, [
                        'drone-dji:CalibratedOpticalCenterX'
                    ], float)
                    self.set_attr_from_xmp_tag('optical_center_y', xtags, [
                        'drone-dji:CalibratedOpticalCenterY'
                    ], float)

                    # Camera make / model for some cameras is stored in the XMP
                    if self.camera_make == '':
                        self.set_attr_from_xmp_tag('camera_make', xtags, [
                            'tiff:Make'
                        ])
                    if self.camera_model == '':
                        self.set_attr_from_xmp_tag('camera_model', xtags, [
                            'tiff:Model'
                        ])

                    # DJI GPS tags
                    self.set_attr_from_xmp_tag('longitude', xtags, [
                        'drone-dji:Longitude'
                    ], float)
                    self.set_attr_from_xmp_tag('latitude', xtags, [
                        'drone-dji:Latitude'
                    ], float)
                    self.set_attr_from_xmp_tag('altitude', xtags, [
                        'drone-dji:AbsoluteAltitude'
                    ], float)
                    self.set_attr_from_xmp_tag('relative_altitude', xtags, [
                        'drone-dji:RelativeAltitude'
                    ], float)

                    # DJI Speed tags
                    if 'drone-dji:FlightXSpeed' in xtags and \
                       'drone-dji:FlightYSpeed' in xtags and \
                       'drone-dji:FlightZSpeed' in xtags:
                        self.set_attr_from_xmp_tag('speed_x', xtags, [
                            'drone-dji:FlightXSpeed'
                        ], float)
                        self.set_attr_from_xmp_tag('speed_y', xtags, [
                            'drone-dji:FlightYSpeed',
                        ], float)
                        self.set_attr_from_xmp_tag('speed_z', xtags, [
                            'drone-dji:FlightZSpeed',
                        ], float)

                    # DJI MS
                    if self.black_level is None and 'Camera:BlackCurrent' in xtags:
                        self.set_attr_from_xmp_tag('black_level', xtags, [
                            'Camera:BlackCurrent'
                        ], str)
                    xmp_exposure = self.get_xmp_tag(xtags, ['drone-dji:ExposureTime'])
                    if xmp_exposure is not None:
                        if isinstance(xmp_exposure, str) and '/' in xmp_exposure:
                            xmp_exposure = self.try_parse_fraction(xmp_exposure)
                        self.exposure_time = float(xmp_exposure) / 1e6 # is in microseconds

                    if 'DLS:Yaw' in xtags:
                        self.set_attr_from_xmp_tag('dls_yaw', xtags, ['DLS:Yaw'], float)
                        self.set_attr_from_xmp_tag('dls_pitch', xtags, ['DLS:Pitch'], float)
                        self.set_attr_from_xmp_tag('dls_roll', xtags, ['DLS:Roll'], float)
                
                    camera_projection = self.get_xmp_tag(xtags, ['Camera:ModelType'])
                    if camera_projection is not None:
                        camera_projection = camera_projection.lower()

                        # Parrot Sequoia's "fisheye" model maps to "fisheye_opencv"
                        # or better yet, replace all fisheye with fisheye_opencv, but wait to change API signature
                        if camera_projection == "fisheye":
                            camera_projection = "fisheye_opencv"

                        if camera_projection in projections:
                            self.camera_projection = camera_projection

                    # OPK
                    self.set_attr_from_xmp_tag('yaw', xtags, ['drone-dji:FlightYawDegree', 'Camera:Yaw'], float)
                    self.set_attr_from_xmp_tag('pitch', xtags, ['drone-dji:GimbalPitchDegree', 'Camera:Pitch'], float)
                    self.set_attr_from_xmp_tag('roll', xtags, ['drone-dji:GimbalRollDegree', 'Camera:Roll'], float)

                except Exception as e:
                    log.WARNING("Cannot read XMP tags for %s: %s" % (self.filename, str(e)))

                # self.set_attr_from_xmp_tag('center_wavelength', xtags, [
                #     'Camera:CentralWavelength'
                # ], float)

                # self.set_attr_from_xmp_tag('bandwidth', xtags, [
                #     'Camera:WavelengthFWHM'
                # ], float)

            # Phantom 4 RTK and GPS accuracy are evaluated once across all
            # blocks so a flag in one block still governs deviations in another.
            try:
                rtk_std_lon = self.get_xmp_tag(merged_xtags, 'drone-dji:RtkStdLon')
                if rtk_std_lon is not None:
                    rtk_flag = self.get_xmp_tag(merged_xtags, 'drone-dji:RtkFlag')
                    if rtk_flag is None or int(float(rtk_flag)) == 50: # 50 = RTK fixed
                        y = float(rtk_std_lon)
                        x = float(self.get_xmp_tag(merged_xtags, 'drone-dji:RtkStdLat'))
                        self.gps_xy_stddev = max(x, y)

                        rtk_std_hgt = self.get_xmp_tag(merged_xtags, 'drone-dji:RtkStdHgt')
                        if rtk_std_hgt is not None:
                            self.gps_z_stddev = float(rtk_std_hgt)
                else:
                    self.set_attr_from_xmp_tag('gps_xy_stddev', merged_xtags, [
                        'Camera:GPSXYAccuracy',
                        'GPSXYAccuracy',
                        'exifEX:GPSHPositioningError' # Skydio X10
                    ], float)
                    self.set_attr_from_xmp_tag('gps_z_stddev', merged_xtags, [
                        'Camera:GPSZAccuracy',
                        'GPSZAccuracy'
                    ], float)
            except Exception as e:
                log.WARNING("Cannot read XMP tags for %s: %s" % (self.filename, str(e)))

            # Account for over-estimation
            if self.gps_xy_stddev is not None:
                self.gps_xy_stddev *= 2.0
            if self.gps_z_stddev is not None:
                self.gps_z_stddev *= 2.0

            if self.is_full_panorama(merged_xtags):
                self.camera_projection = 'spherical'

            if self.camera_make.lower() in ['dji', 'hasselblad']:
                self.read_gimbal_angles(merged_xtags)
            elif autel_tags:
                self.read_gimbal_angles(merged_xtags)
            elif not self.has_ypr():
                self.read_skydio_angles(merged_xtags)
                self.read_parrot_angles(merged_xtags)

            # Normalize to the conventions of the camera angles in __init__
            if self.has_ypr():
                # DJI, Autel, Skydio and Parrot pitch: -90 --> nadir camera, 0 --> camera looks at the horizon
                if self.gimbal_angles or autel_tags or self.camera_make.lower() in ['dji', 'hasselblad']:
                    self.pitch = 90 + self.pitch

                # senseFly roll: 10 --> left side of the camera 10 degrees down
                if self.camera_make.lower() == 'sensefly':
                    self.roll *= -1
        
        # Special case band handling for AeroVironment Quantix images
        # for some reason, they don't store band information in EXIFs
        if self.camera_make.lower() == 'aerovironment' and \
            self.camera_model.lower() == 'quantix':
            matches = re.match(r"IMG_(\d+)_(\w+)\.\w+", self.filename, re.IGNORECASE)
            if matches:
                band_aliases = {
                    'GRN': 'Green',
                    'NIR': 'Nir',
                    'RED': 'Red',
                    'RGB': 'RedGreenBlue',
                }
                self.capture_uuid = matches.group(1)
                self.band_name = band_aliases.get(matches.group(2), matches.group(2))

        # Sanitize band name since we use it in folder paths
        self.band_name = sanitize_band_name(self.band_name)

        self.compute_focal(tags, merged_xtags)
        self.drop_position_without_fix()
        self.compute_opk()

    def is_full_panorama(self, xtags):
        """
        True when the GPano tags name an equirectangular image of the whole sphere.

        The camera model of a panorama needs all 360 by 180 degrees, so a
        panorama of a part of the sphere is none, and neither is a cropped
        image that kept the tags: only the whole sphere is twice as wide as high.
        """
        if str(self.get_xmp_tag(xtags, 'GPano:ProjectionType')).lower() != 'equirectangular':
            return False
        for side in ('Width', 'Height'):
            covered = self.get_xmp_tag(xtags, 'GPano:CroppedAreaImage%sPixels' % side)
            full = self.get_xmp_tag(xtags, 'GPano:FullPano%sPixels' % side)
            if covered != full:
                return False
        return abs(self.width - 2 * self.height) <= 2

    def read_gimbal_angles(self, xtags):
        """
        Replace yaw, pitch and roll with the three angles of the DJI gimbal.

        They only have a meaning together: a gimbal can write a roll of 180
        with a yaw that is turned by 180, for a camera that did not move.
        Without a usable gimbal yaw the angles stay as they are. When all
        three are 0 the drone does not know them, and the photo has no angles.
        """
        try:
            angles = [self.get_xmp_tag(xtags, 'drone-dji:Gimbal%sDegree' % name) for name in ('Yaw', 'Pitch', 'Roll')]
            if None in angles:
                return
            yaw, pitch, roll = map(float, angles)
        except ValueError as e:
            log.WARNING("Cannot read gimbal angles for %s: %s" % (self.filename, str(e)))
            return

        # Some small DJI models write 0 for a gimbal yaw that they do not know,
        # and others, such as the Mini 2, write 0 for all three angles
        if yaw == 0 and roll == 0:
            if pitch == 0:
                self.yaw = self.pitch = self.roll = None
            return

        self.yaw, self.pitch, self.roll = yaw, pitch, roll
        self.gimbal_angles = True

    def read_skydio_angles(self, xtags):
        """
        Set yaw, pitch and roll from the camera orientation of a Skydio drone.

        The tag holds the three angles as elements or as attributes, by the
        firmware. They mean the same as the angles of a DJI gimbal.
        """
        orientation = xtags.get('drone-skydio:CameraOrientationNED')
        if not isinstance(orientation, dict):
            return
        orientation = normalize_xmp_tags(orientation)
        self.set_gimbal_angles([orientation.get('drone-skydio:' + name) for name in ('Yaw', 'Pitch', 'Roll')])

    def read_parrot_angles(self, xtags):
        """
        Set yaw, pitch and roll from the camera angles of a Parrot drone.

        They mean the same as the angles of a DJI gimbal. The Drone angles
        next to them are those of the aircraft and say nothing about the camera.
        """
        names = ['drone-parrot:Camera%sDegree' % name for name in ('Yaw', 'Pitch', 'Roll')]
        if any(name in xtags for name in names):
            self.set_gimbal_angles([self.get_xmp_tag(xtags, name) for name in names])

    def set_gimbal_angles(self, values):
        """Set yaw, pitch and roll from tag values with the meaning of DJI gimbal angles, all three or none."""
        try:
            angles = [float(value) for value in values]
        except (TypeError, ValueError):
            angles = []
        if not angles or not all(map(math.isfinite, angles)):
            log.WARNING("Cannot read camera orientation for %s: yaw, pitch and roll are %s" % (self.filename, values))
            return

        self.yaw, self.pitch, self.roll = angles
        self.gimbal_angles = True

    def compute_focal(self, tags, xtags):
        try:
            self.focal_ratio = self.extract_focal(self.camera_make, self.camera_model, tags, xtags)
        except (IndexError, ValueError) as e:
            log.WARNING("Cannot extract focal ratio for %s: %s" % (self.filename, str(e)))

    def extract_focal(self, make, model, tags, xtags):
        if make != "unknown":
            # remove duplicate 'make' information in 'model'
            model = model.replace(make, "")
        
        sensor_string = (make.strip() + " " + model.strip()).strip().lower()

        sensor_width = None
        if ("EXIF FocalPlaneResolutionUnit" in tags and "EXIF FocalPlaneXResolution" in tags):
            resolution_unit = self.float_value(tags["EXIF FocalPlaneResolutionUnit"])
            mm_per_unit = get_mm_per_unit(resolution_unit)
            if mm_per_unit:
                pixels_per_unit = self.float_value(tags["EXIF FocalPlaneXResolution"])
                if pixels_per_unit <= 0 and "EXIF FocalPlaneYResolution" in tags:
                    pixels_per_unit = self.float_value(tags["EXIF FocalPlaneYResolution"])
                
                if pixels_per_unit > 0 and self.width is not None:
                    units_per_pixel = 1 / pixels_per_unit
                    sensor_width = self.width * units_per_pixel * mm_per_unit

        focal_35 = None
        focal = None
        if "EXIF FocalLengthIn35mmFilm" in tags:
            focal_35 = self.float_value(tags["EXIF FocalLengthIn35mmFilm"])
        if "EXIF FocalLength" in tags:
            focal = self.float_value(tags["EXIF FocalLength"])
        if focal is None and "aux:Lens" in xtags:
            lens = self.get_xmp_tag(xtags, ["aux:Lens"])
            matches = re.search(r'([\d\.]+)mm', str(lens))
            if matches:
                focal = float(matches.group(1))

        if focal_35 is not None and focal_35 > 0:
            focal_ratio = focal_35 / 36.0  # 35mm film produces 36x24mm pictures.
        else:
            if not sensor_width:
                sensor_width = sensor_data().get(sensor_string, None)
            if sensor_width and focal:
                focal_ratio = focal / sensor_width
            else:
                focal_ratio = 0.85

        return focal_ratio

    def set_attr_from_xmp_tag(self, attr, xmp_tags, tags, cast=None):
        v = self.get_xmp_tag(xmp_tags, tags)
        if v is not None:
            if cast is None:
                setattr(self, attr, v)
            else:
                # Handle fractions
                if (cast == float or cast == int) and "/" in v:
                    v = self.try_parse_fraction(v)
                setattr(self, attr, cast(v))
    
    def get_xmp_tag(self, xmp_tags, tags):
        if isinstance(tags, str):
            tags = [tags]
        
        for tag in tags:
            if tag in xmp_tags:
                t = xmp_tags[tag]

                if isinstance(t, string_types):
                    return str(t)
                elif isinstance(t, dict):
                    items = t.get('rdf:Seq', {}).get('rdf:li', {})
                    if items:
                        if isinstance(items, string_types):
                            return items
                        return " ".join(items)
                elif isinstance(t, int) or isinstance(t, float):
                    return t

    
    # From https://github.com/mapillary/OpenSfM/blob/master/opensfm/exif.py
    def get_xmp(self, file):
        xmp_bytes = find_xmp_packet(file)

        if xmp_bytes is not None:
            xmp_str = xmp_bytes.decode('utf8')
            try:
                xdict = x2d.parse(xmp_str)
            except ExpatError as e:
                # NOTE here BeautifulSoup is a more lenient XML parser, in case
                # metadata is malformed, and x2d fails
                from bs4 import BeautifulSoup
                xmp_str = str(BeautifulSoup(xmp_str, 'xml'))
                xdict = x2d.parse(xmp_str)
                log.WARNING("%s has malformed XMP XML (but we fixed it)" % self.filename)
            xdict = xdict.get('x:xmpmeta', {})
            xdict = xdict.get('rdf:RDF', {})
            xdict = xdict.get('rdf:Description', {})
            if isinstance(xdict, list):
                return xdict
            else:
                return [xdict]
        else:
            return []

    def dms_to_decimal(self, dms, sign):
        """Converts dms coords to decimal degrees"""
        degrees, minutes, seconds = self.float_values(dms)
        
        if degrees is not None and minutes is not None and seconds is not None:
            return (-1 if sign.values[0] in 'SWsw' else 1) * (
                degrees +
                minutes / 60 +
                seconds / 3600
            )

    def float_values(self, tag):
        if isinstance(tag.values, list):
            result = []
            for v in tag.values:
                if isinstance(v, int):
                    result.append(float(v))
                elif isinstance(v, tuple) and len(v) == 1 and isinstance(v[0], float):
                    result.append(v[0])
                elif v.den != 0:
                    result.append(float(v.num) / float(v.den))
                else:
                    result.append(None)
            return result
        elif hasattr(tag.values, 'den'):
            return [float(tag.values.num) / float(tag.values.den) if tag.values.den != 0 else None]
        else:
            return [None]

    def float_value(self, tag):
        v = self.float_values(tag)
        if len(v) > 0:
            return v[0]

    def int_values(self, tag):
        if isinstance(tag.values, list):
            return [int(v) for v in tag.values]
        elif isinstance(tag.values, str) and tag.values == '':
            return []
        else:
            return [int(tag.values)]

    def int_value(self, tag):
        v = self.int_values(tag)
        if len(v) > 0:
            return v[0]

    def list_values(self, tag):
        return " ".join(map(str, tag.values))

    def try_parse_fraction(self, val):
        parts = val.split("/")
        if len(parts) == 2:
            try:
                num, den = map(float, parts)
                return num / den if den != 0 else val
            except ValueError:
                pass
        return val 

    def get_radiometric_calibration(self):
        if isinstance(self.radiometric_calibration, str):
            parts = self.radiometric_calibration.split(" ")
            if len(parts) == 3:
                return list(map(float, parts))

        return [None, None, None]
    
    def get_dark_level(self):
        if self.black_level:
            levels = np.array([float(v) for v in self.black_level.split(" ")])
            return levels.mean()

    def get_gain(self):
        if self.gain is not None:
            return self.gain
        elif self.iso_speed:
            #(gain = ISO/100)
            return self.iso_speed / 100.0

    def get_vignetting_center(self):
        if self.vignetting_center:
            parts = self.vignetting_center.split(" ")
            if len(parts) == 2:
                return list(map(float, parts))
        return [None, None]

    def get_vignetting_polynomial(self):
        if self.vignetting_polynomial:
            parts = self.vignetting_polynomial.split(" ")
            if len(parts) > 0:
                coeffs = list(map(float, parts))

                # Different camera vendors seem to use different ordering for the coefficients
                if self.camera_make != "Sentera":
                    coeffs.reverse()

                return coeffs

    def get_band_calibration(self):
        """
        Factory calibration of a multispectral lens of the DJI Mavic 3M, as its
        image processing guide (v1.0, 2023.08) describes it.

        :return (camera matrix, OpenCV distortion coefficients, homography from
            the undistorted image to the image plane that all bands share),
            or None when the photo does not carry a usable calibration
        """
        if not self.is_make_model("DJI", "M3M"):
            return None
        if None in (self.dewarp_data, self.calibrated_hmatrix, self.optical_center_x, self.optical_center_y):
            return None

        # The values are in pixels of the original image. The designed optical
        # center is the middle of it, so this fails for a resized copy.
        if abs(self.width - 2 * self.optical_center_x) > 2 or abs(self.height - 2 * self.optical_center_y) > 2:
            return None

        try:
            # yyyy-mm-dd;fx,fy,cx,cy,k1,k2,p1,p2,k3
            fx, fy, cx, cy, *distortion = map(float, self.dewarp_data.split(";")[-1].split(","))
            homography = np.array(list(map(float, self.calibrated_hmatrix.split(",")))).reshape(3, 3)
        except ValueError as e:
            log.WARNING("Cannot read the lens calibration of %s: %s" % (self.filename, str(e)))
            return None

        camera = np.array([[fx, 0, self.optical_center_x + cx],
                           [0, fy, self.optical_center_y + cy],
                           [0, 0, 1]])
        if len(distortion) != 5 or np.linalg.det(homography @ camera) == 0:
            log.WARNING("Cannot use the lens calibration of %s" % self.filename)
            return None

        return camera, np.array(distortion), homography

    def read_capture_time(self, tags):
        """
        Set utc_time from the EXIF tags.

        Skydio drones write only the digitized time. A photo that does not
        name the time zone of its camera counts as taken in UTC.
        """
        name = next((n for n in ('Original', 'Digitized') if 'EXIF DateTime' + n in tags), None)
        if name is None:
            return
        utc_time = datetime.strptime(tags['EXIF DateTime' + name].values, "%Y:%m:%d %H:%M:%S").replace(tzinfo=timezone.utc)

        # The digits after the decimal point: "02" is 0.02 seconds
        subsec = re.match(r'\s*(-?)(\d+)', str(tags['EXIF SubSecTime'].values)) if 'EXIF SubSecTime' in tags else None
        if subsec:
            utc_time += timedelta(seconds=float('%s0.%s' % subsec.groups()))

        # Blank when the camera does not know its time zone
        offset = re.match(r'([+-])(\d\d):(\d\d)', str(tags['EXIF OffsetTime' + name].values)) if 'EXIF OffsetTime' + name in tags else None
        if offset:
            sign, hours, minutes = offset.groups()
            utc_time -= int(sign + '1') * timedelta(hours=int(hours), minutes=int(minutes))

        self.utc_time = utc_time.timestamp() * 1000.0

    def get_utc_time(self):
        if self.utc_time:
            return datetime.fromtimestamp(self.utc_time / 1000, timezone.utc)

    def get_photometric_exposure(self):
        # H ~= (exposure_time) / (f_number^2)
        if self.fnumber is not None and self.exposure_time is not None and self.exposure_time > 0 and self.fnumber > 0:
            return self.exposure_time / (self.fnumber * self.fnumber)

    def get_horizontal_irradiance(self):
        if self.horizontal_irradiance is not None:
            scale = 1.0 # Assumed
            if self.irradiance_scale_to_si is not None:
                scale = self.irradiance_scale_to_si
            elif self.camera_make == "MicaSense" and self.camera_model in ["RedEdge-P", "RedEdge-P", "RedEdge-M", "Altum", "Altum-PT"]:
                scale = 0.01
            
            return self.horizontal_irradiance * scale
        elif self.camera_make == "DJI" and self.spectral_irradiance is not None:
            # Phantom 4 Multispectral saves this value in @drone-dji:Irradiance
            return self.spectral_irradiance
    
    def get_sun_sensor(self):
        if self.sun_sensor is not None:
            # TODO: Presence of XMP:SunSensorExposureTime
            # and XMP:SunSensorSensitivity might
            # require additional logic. If these two tags are present, 
            # then sun_sensor is not in physical units?
            return self.sun_sensor / 65535.0 # normalize uint16 (is this correct?)
        elif self.spectral_irradiance is not None:
            scale = 1.0 # Assumed
            if self.irradiance_scale_to_si is not None:
                scale = self.irradiance_scale_to_si
            
            return self.spectral_irradiance * scale

    def get_dls_pose(self):
        if self.dls_yaw is not None:
            return [self.dls_yaw, self.dls_pitch, self.dls_roll]
        return [0.0, 0.0, 0.0]

    def get_bit_depth_max(self):
        if self.bits_per_sample:
            return float(2 ** self.bits_per_sample)
        else:
            # If it's a JPEG, this must be 256
            _, ext = os.path.splitext(self.filename)
            if ext.lower() in [".jpeg", ".jpg"]:
                return 256.0

        return None

    def get_capture_id(self):
        # Use capture UUID first, capture time as fallback
        if self.capture_uuid is not None:
            return self.capture_uuid

        return self.get_utc_time()

    def get_gps_dop(self):
        xy = -9999
        z = -9999
        if self.gps_xy_stddev is not None:
            xy = z = self.gps_xy_stddev
        if self.gps_z_stddev is not None:
            z = self.gps_z_stddev
        if z < 0:
            z = xy
        if xy > 0 and z > 0:
            return (xy, z)

        return None

    def override_gps_dop(self, dop):
        self.gps_xy_stddev = self.gps_z_stddev = dop
    
    def adjust_z_offset(self, z_offset):
        if self.altitude is not None:
            self.altitude += z_offset
        else:
            self.altitude = z_offset

    def override_camera_projection(self, camera_projection):
        if camera_projection in projections:
            self.camera_projection = camera_projection

    def is_thermal(self):
        #Added for support M2EA camera sensor
        if(self.camera_make == "DJI" and self.camera_model == "MAVIC2-ENTERPRISE-ADVANCED" and self.width == 640 and self.height == 512):
            return True
        #Added for support DJI H20T camera sensor
        if(self.camera_make == "DJI" and self.camera_model == "ZH20T" and self.width == 640 and self.height == 512):
            return True
        return self.band_name.upper() in ["LWIR"] # TODO: more?
    
    def is_rgb(self):
        return self.band_name.upper() in ["RGB", "REDGREENBLUE"]

    def camera_id(self):
        return " ".join(
                [
                    "v2",
                    self.camera_make.strip(),
                    self.camera_model.strip(),
                    str(int(self.width)),
                    str(int(self.height)),
                    self.camera_projection,
                    str(float(self.focal_ratio))[:6],
                ]
            ).lower()

    def to_opensfm_exif(self, rolling_shutter = False, rolling_shutter_readout = 0, gps_accuracy = 10.0, horizon_angles = False):
        """
        Return the metadata that OpenSfM reads for this photo.

        OpenSfM pairs the photos by the point where the camera axis meets the
        ground. Near the horizon that point is too far away to be of use, so
        the angles of such a photo are left out and its position counts,
        unless horizon_angles is set.
        """
        capture_time = 0.0
        if self.utc_time is not None:
            capture_time = self.utc_time / 1000.0
        
        gps = {}
        has_gps = self.latitude is not None and self.longitude is not None
        if has_gps:
            gps['latitude'] = self.latitude
            gps['longitude'] = self.longitude
            if self.altitude is not None:
                gps['altitude'] = self.altitude
            else:
                gps['altitude'] = 0.0

            dop = self.get_gps_dop()
            if dop is None:
                dop = default_gps_dop(gps_accuracy)
            
            gps['latitude_std'] = dop[0]
            gps['longitude_std'] = dop[0]
            gps['altitude_std'] = dop[1]

        d = {
            "make": self.camera_make,
            "model": self.camera_model,
            "width": self.width,
            "height": self.height,
            "projection_type": self.camera_projection,
            "focal_ratio": self.focal_ratio,
            "orientation": self.orientation,
            "capture_time": capture_time,
            "gps": gps,
            "camera": self.camera_id()
        }

        if self.has_opk() and (horizon_angles or self.looks_at_ground()):
            d['opk'] = {
                'omega': self.omega,
                'phi': self.phi,
                'kappa': self.kappa
            }
        
        if self.relative_altitude is not None:
            d['relative_altitude'] = self.relative_altitude
        
        # Speed is not useful without GPS
        if self.has_speed() and has_gps:
            d['speed'] = [self.speed_y, self.speed_x, self.speed_z]
        
        if rolling_shutter:
            d['rolling_shutter'] = get_rolling_shutter_readout(self, rolling_shutter_readout)
        
        return d

    def has_ypr(self):
        return self.yaw is not None and \
            self.pitch is not None and \
            self.roll is not None
    
    def has_opk(self):
        return self.omega is not None and \
            self.phi is not None and \
            self.kappa is not None
    
    def looks_at_ground(self):
        """True when the camera looks at least MIN_ANGLE_BELOW_HORIZON down, by its omega and phi."""
        # The share of the viewing direction that points down:
        # 1 at nadir, 0 at the horizon, negative above it
        down = math.cos(math.radians(self.omega)) * math.cos(math.radians(self.phi))
        return down >= math.sin(math.radians(MIN_ANGLE_BELOW_HORIZON))

    def has_speed(self):
        return self.speed_x is not None and \
                self.speed_y is not None and \
                self.speed_z is not None

    def has_geo(self):
        return self.latitude is not None and \
            self.longitude is not None

    def has_altitude(self):
        """False also for an altitude of exactly 0, which a camera writes when it knows none"""
        return self.altitude is not None and self.altitude != 0
    
    def compute_opk(self):
        if self.has_ypr() and self.has_geo():
            alt = self.altitude if self.altitude is not None else 0.0

            # For gimbal angles OpenSfM takes the pitch from the horizon and
            # applies the offset to nadir after the roll
            pitch = self.pitch - 90 if self.gimbal_angles else self.pitch
            opk = opk_from_ypr(self.latitude, self.longitude, alt,
                               self.yaw, pitch, self.roll, self.gimbal_angles)

            if opk is None:
                log.WARNING("Cannot compute OPK angles, divider = 0")
                return

            self.omega = opk['omega']
            self.phi = opk['phi']
            self.kappa = opk['kappa']

    def get_capture_megapixels(self):
        if self.exif_width is not None and self.exif_height is not None:
            # Accurate so long as resizing / postprocess software
            # did not fiddle with the tags
            return self.exif_width * self.exif_height / 1e6
        elif self.width is not None and self.height is not None:
            # Fallback, might not be accurate since the image
            # could have been resized
            return self.width * self.height / 1e6
        else:
            return 0.0
    
    def is_make_model(self, make, model):
        return self.camera_make.lower() == make.lower() and self.camera_model.lower() == model.lower()
