import math
import re
import cv2
import os
from modules import dls
import numpy as np
from modules import log
from modules.concurrency import parallel_map
from opensfm.io import imread

from skimage import exposure
from skimage.morphology import disk
from skimage.filters import rank, gaussian

# Loosely based on https://github.com/micasense/imageprocessing/blob/master/micasense/utils.py

def dn_to_radiance(photo, image):
    """
    Convert Digital Number values to Radiance values
    :param photo ODM_Photo
    :param image numpy array containing image data
    :return numpy array with radiance image values
    """

    image = image.astype("float32")
    if len(image.shape) != 3:
        raise ValueError("Image should have shape length of 3 (got: %s)" % len(image.shape))
    
    # Thermal (this should never happen, but just in case..)
    if photo.is_thermal():
        return image

    # All others
    a1, a2, a3 = photo.get_radiometric_calibration()
    dark_level = photo.get_dark_level()

    exposure_time = photo.exposure_time
    gain = photo.get_gain()
    gain_adjustment = photo.gain_adjustment

    V, x, y = vignette_map(photo)
    if x is None:
        x, y = np.meshgrid(np.arange(photo.width), np.arange(photo.height))

    if dark_level is not None:
        image -= dark_level

    # Normalize DN to 0 - 1.0
    bit_depth_max = photo.get_bit_depth_max()
    if bit_depth_max:
        image /= bit_depth_max
    else:
        log.WARNING("Cannot normalize DN for %s, bit depth is missing" % photo.filename)
    
    if V is not None:
        # vignette correction
        V = np.repeat(V[:, :, np.newaxis], image.shape[2], axis=2)
        image *= V

    if exposure_time and a2 is not None and a3 is not None:
        # row gradient correction
        R = 1.0 / (1.0 + a2 * y / exposure_time - a3 * y)
        R = np.repeat(R[:, :, np.newaxis], image.shape[2], axis=2)
        image *= R
    
    # Floor any negative radiances to zero (can happen due to noise around blackLevel)
    if dark_level is not None:
        image[image < 0] = 0
    
    # apply the radiometric calibration - i.e. scale by the gain-exposure product and
    # multiply with the radiometric calibration coefficient

    if gain is not None and exposure_time is not None:
        image /= (gain * exposure_time)
    
    if a1 is not None:
        # multiply with the radiometric calibration coefficient
        image *= a1

    if gain_adjustment is not None:
        image *= gain_adjustment

    return image

def vignette_map(photo):
    x_vc, y_vc = photo.get_vignetting_center()
    polynomial = photo.get_vignetting_polynomial()

    if x_vc and polynomial:
        # append 1., so that we can call with numpy polyval
        polynomial.append(1.0)
        vignette_poly = np.array(polynomial)

        # perform vignette correction
        # get coordinate grid across image
        x, y = np.meshgrid(np.arange(photo.width), np.arange(photo.height))

        # meshgrid returns transposed arrays
        # x = x.T
        # y = y.T

        # compute matrix of distances from image center
        r = np.hypot((x - x_vc), (y - y_vc))

        # compute the vignette polynomial for each distance - we divide by the polynomial so that the
        # corrected image is image_corrected = image_original * vignetteCorrection
        vignette = np.polyval(vignette_poly, r)

        # DJI is special apparently
        if photo.camera_make != "DJI":
            vignette = 1.0 / vignette

        return vignette, x, y
    
    return None, None, None

def has_radiometric_calibration(photo, use_sun_sensor=True):
    """
    Return True when photo is thermal or carries data that radiometric
    calibration uses: horizontal irradiance, a usable sun sensor value when
    use_sun_sensor is True, or calibration coefficients.
    """
    if photo.is_thermal():
        return True
    if photo.get_horizontal_irradiance() is not None:
        return True
    if use_sun_sensor and photo.get_sun_sensor() and photo.has_geo():
        return True
    try:
        coeffs = photo.get_radiometric_calibration()
    except ValueError:
        return False
    return any(c is not None for c in coeffs)

def dn_to_reflectance(photo, image, use_sun_sensor=True):
    radiance = dn_to_radiance(photo, image)
    irradiance = compute_irradiance(photo, use_sun_sensor=use_sun_sensor)
    reflectance = radiance * math.pi / irradiance
    reflectance[reflectance < 0.0] = 0.0
    reflectance[reflectance > 1.0] = 1.0
    return reflectance.astype("float32")

def compute_irradiance(photo, use_sun_sensor=True):
    # Thermal (this should never happen, but just in case..)
    if photo.is_thermal():
        return 1.0

    # Some cameras (Micasense, DJI) store the value (nice! just return)
    hirradiance = photo.get_horizontal_irradiance()
    if hirradiance is not None:
        return hirradiance

    # TODO: support for calibration panels

    # The angle of the sun depends on the position
    if use_sun_sensor and photo.get_sun_sensor() and photo.has_geo():
        # Estimate it
        dls_orientation_vector = np.array([0,0,-1])
        sun_vector_ned, sensor_vector_ned, sun_sensor_angle, \
        solar_elevation, solar_azimuth = dls.compute_sun_angle([photo.latitude, photo.longitude],
                                        photo.get_dls_pose(),
                                        photo.get_utc_time(),
                                        dls_orientation_vector)

        angular_correction = dls.fresnel(sun_sensor_angle)

        # TODO: support for direct and scattered irradiance

        direct_to_diffuse_ratio = 6.0 # Assumption, clear skies
        spectral_irradiance = photo.get_sun_sensor()

        percent_diffuse = 1.0 / direct_to_diffuse_ratio
        sensor_irradiance = spectral_irradiance / angular_correction

        # Find direct irradiance in the plane normal to the sun
        untilted_direct_irr = sensor_irradiance / (percent_diffuse + np.cos(sun_sensor_angle))
        direct_irradiance = untilted_direct_irr
        scattered_irradiance = untilted_direct_irr * percent_diffuse

        # compute irradiance on the ground using the solar altitude angle
        horizontal_irradiance = direct_irradiance * np.sin(solar_elevation) + scattered_irradiance
        return horizontal_irradiance
    elif use_sun_sensor:
        log.WARNING("No sun sensor values or no position found for %s" % photo.filename)
    
    return 1.0

def get_photos_by_band(multi_camera, user_band_name):
    band_name = get_primary_band_name(multi_camera, user_band_name)

    for band in multi_camera:
        if band['name'] == band_name:
            return band['photos']


def get_primary_band_name(multi_camera, user_band_name):
    if len(multi_camera) < 1:
        raise Exception("Invalid multi_camera list")
    
    # Pick RGB, or Green, or Blue, in this order, if available, otherwise first band
    if user_band_name == "auto":
        for aliases in [['rgb', 'redgreenblue'], ['green', 'g'], ['blue', 'b']]:
            for band in multi_camera:
                if band['name'].lower() in aliases:
                    return band['name']
                
        return multi_camera[0]['name']

    for band in multi_camera:
        if band['name'].lower() == user_band_name.lower():
            return band['name']
    
    band_name_fallback = multi_camera[0]['name']

    log.WARNING("Cannot find band name \"%s\", will use \"%s\" instead" % (user_band_name, band_name_fallback))
    return band_name_fallback


def compute_band_maps(multi_camera, primary_band):
    """
    Computes maps of: 
     - { photo filename --> associated primary band photo } (s2p)
     - { primary band filename --> list of associated secondary band photos } (p2s)
    by looking at capture UUID, capture time or filenames as a fallback
    """
    band_name = get_primary_band_name(multi_camera, primary_band)
    primary_band_photos = None
    for band in multi_camera:
        if band['name'] == band_name:
            primary_band_photos = band['photos']
            break
    
    # Try using capture time as the grouping factor
    try:
        unique_id_map = {}
        s2p = {}
        p2s = {}

        for p in primary_band_photos:
            uuid = p.get_capture_id()
            if uuid is None:
                raise Exception("Cannot use capture time (no information in %s)" % p.filename)
            
            # Should be unique across primary band
            if unique_id_map.get(uuid) is not None:
                raise Exception("Unreliable UUID/capture time detected (duplicate)")

            unique_id_map[uuid] = p
        
        for band in multi_camera:
            photos = band['photos']

            for p in photos:
                uuid = p.get_capture_id()
                if uuid is None:
                    raise Exception("Cannot use UUID/capture time (no information in %s)" % p.filename)
                
                # Should match the primary band
                if unique_id_map.get(uuid) is None:
                    raise Exception("Unreliable UUID/capture time detected (no primary band match)")

                s2p[p.filename] = unique_id_map[uuid]

                if band['name'] != band_name:
                    p2s.setdefault(unique_id_map[uuid].filename, []).append(p)

        return s2p, p2s
    except Exception as e:
        # Fallback on filename conventions
        log.WARNING("%s, will use filenames instead" % str(e))

        filename_map = {}
        s2p = {}
        p2s = {}
        file_regex = re.compile(r"^(.+)[-_]\w+(\.[A-Za-z]{3,4})$")

        for p in primary_band_photos:
            filename_without_band = re.sub(file_regex, "\\1\\2", p.filename)

            # Quick check
            if filename_without_band == p.filename:
                raise Exception("Cannot match bands by filename on %s, make sure to name your files [filename]_band[.ext] uniformly." % p.filename)

            filename_map[filename_without_band] = p

        for band in multi_camera:
            photos = band['photos']

            for p in photos:
                filename_without_band = re.sub(file_regex, "\\1\\2", p.filename)

                # Quick check
                if filename_without_band == p.filename:
                    raise Exception("Cannot match bands by filename on %s, make sure to name your files [filename]_band[.ext] uniformly." % p.filename)
                
                if not filename_without_band in filename_map:
                    raise Exception("Cannot match bands by filename on %s, make sure to name your files [filename]_band[.ext] uniformly, check that your images have the appropriate CaptureUUID XMP tag and that no images are missing." % p.filename)
                    
                s2p[p.filename] = filename_map[filename_without_band]

                if band['name'] != band_name:
                    p2s.setdefault(filename_map[filename_without_band].filename, []).append(p)

        return s2p, p2s

def compute_band_alignment(multi_camera, primary_band_name, images_path, s2p, max_concurrency=1):
    """
    Find how each secondary band moves onto the primary band.

    A band that carries the factory calibration of its lens is moved by it, see
    align_calibrated_band. Other bands get the matrix that a search in the
    images finds.

    :param s2p { photo filename --> associated primary band photo }
    :return { band name --> function(photo, image) that returns the image on the
        pixel grid of the primary band }. A band without a result is missing.
    """
    log.INFO("Computing band alignment")

    alignment = {}

    for band in multi_camera:
        name = band['name']
        if name == primary_band_name:
            continue

        captures = [(p, s2p[p.filename]) for p in band['photos'] if p.filename in s2p]

        if len(captures) == len(band['photos']) and \
                all(p.get_band_calibration() is not None for capture in captures for p in capture):
            alignment[name] = align_calibrated_band(name, primary_band_name, captures, images_path, s2p, max_concurrency)
            continue

        match = search_alignment_matrix(band, images_path, s2p, max_concurrency)
        if match is not None:
            align = align_with_matrix(match)
            log.INFO("%s band will be aligned using warp matrix %s (score: %s)" % (name, match['warp_matrix'], match['score']))
            alignment[name] = align

            # The pixels of a thermal image are too large to check it
            if not band['photos'][0].is_thermal():
                check = check_alignment(align, sample_captures(captures)[1], images_path, max_concurrency)
                log.INFO("%s band compared with the %s band: %s" % (name, primary_band_name, check['report']))
                if not check['confirmed']:
                    log.WARNING("The alignment of band %s could not be confirmed in the images. Check that it lines up with the %s band in the results." % (name, primary_band_name))
        else:
            log.WARNING("Cannot find alignment matrix for band %s, The band might end up misaligned!" % name)

    return alignment

def align_calibrated_band(name, primary_band_name, captures, images_path, s2p, max_concurrency, max_candidates=5, max_kept=4.0):
    """
    Move a band by the factory calibration, plus what it leaves in the images.

    The first of these that other captures confirm is used: one shift, one shift
    and one scale, a matrix from the search in the images. When none is
    confirmed, the calibration stays, with what was measured if that is better.

    :param captures list of (photo, primary band photo), in any order
    :param max_candidates matrices of the search to check
    :param max_kept median distance in pixels up to which a measured result is
        better than none. The rows of a crop that are closer than this do not
        show in the edges that are compared, so it is no crop row off.
    :return function(photo, image) that moves an image onto its primary band
    """
    # The order of the photos is that of the file system
    captures = sorted(captures, key=lambda capture: capture[0].filename)
    fit_captures, check_captures = sample_captures(captures)

    def check(align, how):
        result = check_alignment(align, check_captures, images_path, max_concurrency)
        log.INFO("%s band moved by %s, compared with the %s band: %s" % (name, how, primary_band_name, result['report']))
        return result

    measured = []
    for measure in (measure_shift, measure_shift_and_scale):
        fit, report = measure(fit_captures, images_path, s2p, max_concurrency)
        if fit is None:
            log.INFO("%s band compared with the %s band: %s" % (name, primary_band_name, report))
            break

        shift, scale = fit
        how = "the calibration in the images and a shift of (%.2f, %.2f) pixels" % tuple(shift)
        if scale != 0:
            how += " and a scale of %.5f" % (1 + scale)
        align = align_with_calibration(s2p, shift, scale)
        result = check(align, how)
        if result['confirmed']:
            log.INFO("%s band will be aligned using %s" % (name, how))
            return align
        measured.append((result['median'], how, align))

    log.WARNING("The calibration in the images could not be confirmed for band %s, will search for the alignment" % name)

    checked = {photo.filename for photo, _ in check_captures}
    photos = [photo for photo, _ in captures if photo.filename not in checked]
    for match in rank_matches(find_matches(photos, images_path, s2p, max_concurrency))[:max_candidates]:
        align = align_with_matrix(match)
        if check(align, "a matrix from the search")['confirmed']:
            log.INFO("%s band will be aligned using warp matrix %s (score: %s)" % (name, match['warp_matrix'], match['score']))
            return align

    calibration = align_with_calibration(s2p, (0, 0))
    unmoved = check(calibration, "the calibration in the images alone")['median']
    if measured:
        median, how, align = min(measured, key=lambda m: m[0])
        if median < unmoved and median <= max_kept:
            log.WARNING("No alignment of band %s could be confirmed in the images, will use %s. It was %.1f pixels off, less than the calibration alone. Check that the band lines up with the %s band in the results." % (name, how, median, primary_band_name))
            return align

    log.WARNING("No alignment of band %s could be confirmed in the images, will use the calibration in the images alone. The band can be off by the shift that could not be measured. Check that it lines up with the %s band in the results." % (name, primary_band_name))
    return calibration

def sample_captures(captures, max_samples=12):
    """
    Pick captures spread over the flight.
    :return (captures to measure a shift on, other captures to check it on)
    """
    count = min(len(captures), max_samples)
    samples = [captures[(2 * i + 1) * len(captures) // (2 * count)] for i in range(count)]
    return samples[::2], samples[1::2]

def align_with_calibration(s2p, shift, scale=0.0):
    """
    :param shift (x, y) in pixels, see calibrated_positions
    :param scale see calibrated_positions
    :return function(photo, image) that moves an image onto its primary band
    """
    def align(photo, image):
        x, y = calibrated_positions(photo, s2p[photo.filename], shift, scale)
        return cv2.remap(image, x, y, cv2.INTER_LINEAR)
    return align

def align_with_matrix(match):
    """
    :param match warp_matrix and dimension, from search_alignment_matrix
    :return function(photo, image) that moves an image onto its primary band
    """
    def align(photo, image):
        return align_image(image, match['warp_matrix'], match['dimension'])
    return align

def calibrated_positions(photo, primary_photo, shift, scale=0.0):
    """
    Follow the steps of the DJI Mavic 3M image processing guide backwards, from
    the pixels of the raw primary image to the raw image of another band.
    :param shift (x, y) in pixels to add in the plane that all bands share. The
        distance between two lenses is a shift there, not in the raw images.
    :param scale how much the band grows around the middle of that plane, 0.001
        for a thousandth. Its lens can have another focal length in the air than
        in the factory.
    :return (x, y) position in the image of photo, for each pixel of primary_photo
    """
    camera, distortion, homography = photo.get_band_calibration()
    primary_camera, primary_distortion, primary_homography = primary_photo.get_band_calibration()

    x, y = np.meshgrid(np.arange(primary_photo.width, dtype=np.float32),
                       np.arange(primary_photo.height, dtype=np.float32))
    points = np.dstack((x, y)).reshape(-1, 1, 2)
    points = cv2.undistortPoints(points, primary_camera, primary_distortion, P=primary_camera)

    # Through the shared plane, to normalized coordinates of the band
    rest = np.array([[1 + scale, 0, shift[0] - scale * primary_photo.width / 2],
                     [0, 1 + scale, shift[1] - scale * primary_photo.height / 2],
                     [0, 0, 1]])
    points = cv2.perspectiveTransform(points, np.linalg.inv(homography @ camera) @ rest @ primary_homography)
    x, y = cv2.split(points.reshape(primary_photo.height, primary_photo.width, 2))

    # Distortion model of OpenCV. cv2.projectPoints is several times slower
    k1, k2, p1, p2, k3 = distortion.astype(np.float32)
    r2 = x * x + y * y
    radial = 1 + r2 * (k1 + r2 * (k2 + r2 * k3))
    xd = x * radial + 2 * p1 * x * y + p2 * (r2 + 2 * x * x)
    yd = y * radial + p1 * (r2 + 2 * y * y) + 2 * p2 * x * y

    return (xd * np.float32(camera[0, 0]) + np.float32(camera[0, 2]),
            yd * np.float32(camera[1, 1]) + np.float32(camera[1, 2]))

def measure_shift(captures, images_path, s2p, max_concurrency):
    """
    :return ((shift (x, y), 0) that the calibration needs, report), or
        (None, report) when too few tiles match
    """
    shift = np.zeros(2)
    # Offsets are measured in the raw images, so a large one needs a second look
    for _ in range(2):
        offsets, _, tiles = measure_offsets(align_with_calibration(s2p, shift), captures, images_path, max_concurrency)
        if not enough_tiles(offsets, tiles):
            return None, "%d of %d tiles match, less than half, so no shift can be measured" % (len(offsets), tiles)
        shift += np.median(offsets, axis=0)
    return (shift, 0.0), None

def measure_shift_and_scale(captures, images_path, s2p, max_concurrency, max_move=5.0):
    """
    Measure one scale together with the shift.

    :param max_move pixels that the scale may move a corner of the image. This is
        about twice the most that was seen on public images of four Mavic 3M, and
        less than the reach in which tile_offsets finds a tile.
    :return ((shift (x, y), scale), report), or (None, report) without a usable fit
    """
    primary_photo = captures[0][1]
    middle = np.array([primary_photo.width, primary_photo.height]) / 2

    shift, scale = np.zeros(2), 0.0
    for _ in range(3):
        offsets, places, tiles = measure_offsets(align_with_calibration(s2p, shift, scale), captures, images_path, max_concurrency)
        if not enough_tiles(offsets, tiles):
            return None, "%d of %d tiles match, less than half, so no scale can be measured" % (len(offsets), tiles)

        # Tiles on one side cannot tell a scale from a shift. An even spread
        # puts a quarter of the tiles into each quarter of the image.
        right, lower = (places > middle).T
        if min(np.mean(quarter) for quarter in (right & lower, right & ~lower, ~right & lower, ~right & ~lower)) < 1 / 8:
            return None, "the %d tiles that match do not cover the image, so no scale can be measured" % len(offsets)

        shift_change, scale_change = fit_shift_and_scale(places - middle, offsets)
        shift += shift_change
        scale += scale_change

    move = abs(scale) * np.hypot(*middle)
    if move > max_move:
        return None, "a scale of %.5f moves the corners by %.1f pixels, above the limit of %.1f" % (1 + scale, move, max_move)
    return (shift, scale), None

def fit_shift_and_scale(places, offsets):
    """
    Fit offsets = shift + scale * places with the least sum of distances, so that
    single bad tiles hardly count.
    :param places (x, y) of the tiles, from the middle of the image
    :return (shift (x, y), scale)
    """
    count = len(places)
    equations = np.zeros((2 * count, 3))
    equations[:count, 0] = equations[count:, 1] = 1
    equations[:, 2] = places.T.ravel()
    values = offsets.T.ravel()

    weights = np.ones(count)
    for _ in range(20):
        root = np.sqrt(np.tile(weights, 2))
        fit = np.linalg.lstsq(equations * root[:, np.newaxis], values * root, rcond=None)[0]
        left = (values - equations @ fit).reshape(2, count)
        weights = 1 / np.maximum(np.hypot(*left), 0.05)
    return fit[:2], float(fit[2])

def enough_tiles(offsets, tiles):
    """At least half of the tiles match"""
    return len(offsets) > 0 and len(offsets) >= tiles / 2

def check_alignment(align, captures, images_path, max_concurrency, max_median=1.0, max_p90=2.0):
    """
    Check an alignment in the images: at least half of the tiles can be matched,
    and the matches are within a pixel or two of their place.
    :return { confirmed, median distance in pixels (infinite without a match),
        report: the numbers in words, and the limits that failed }
    """
    offsets, _, tiles = measure_offsets(align, captures, images_path, max_concurrency)
    report = "%d of %d tiles match" % (len(offsets), tiles)
    failed = [] if enough_tiles(offsets, tiles) else ["less than half of the tiles match"]
    median = float('inf')

    if len(offsets) > 0:
        distances = np.hypot(offsets[:, 0], offsets[:, 1])
        median, p90 = np.median(distances), np.percentile(distances, 90)
        report += ", they are off by %.2f pixels (median) and %.2f pixels (90th percentile)" % (median, p90)
        if median > max_median:
            failed.append("the median is above the limit of %.1f" % max_median)
        if p90 > max_p90:
            failed.append("the 90th percentile is above the limit of %.1f" % max_p90)

    if failed:
        report += ". Not confirmed: " + ", ".join(failed)
    return {'confirmed': not failed, 'median': median, 'report': report}

def measure_offsets(align, captures, images_path, max_concurrency):
    """
    Measure how far off an alignment leaves the band in a few captures.
    :param align function(photo, image) to measure
    :param captures list of (photo, primary band photo)
    :return (array of the offsets (x, y) of the tiles that match, array of the
        middles (x, y) of these tiles, number of tiles)
    """
    results = {}

    def measure(capture):
        photo, primary_photo = capture
        try:
            image = read_gray(os.path.join(images_path, photo.filename))
            primary_image = read_gray(os.path.join(images_path, primary_photo.filename))
            # The second channel tells the image from the empty border
            aligned = align(photo, np.dstack((image, np.ones_like(image))))
            results[photo.filename] = tile_offsets(aligned[:, :, 0], aligned[:, :, 1] > 0.99, primary_image)
        except Exception as e:
            log.WARNING("Cannot measure the band alignment of %s: %s" % (photo.filename, str(e)))

    parallel_map(measure, captures, max_concurrency, single_thread_fallback=False)

    # In the order of the captures, whichever thread was first
    results = [results[photo.filename] for photo, _ in captures if photo.filename in results]
    offsets = [offset for matches, _, _ in results for offset in matches]
    places = [place for _, matches, _ in results for place in matches]
    return np.array(offsets).reshape(-1, 2), np.array(places).reshape(-1, 2), sum(tiles for _, _, tiles in results)

def tile_offsets(image, valid, primary_image, tile=256, reach=8, min_score=0.2):
    """
    Compare the edges of two images of the same size, tile by tile.

    The whole images are compared first. The rows of a crop look the same one
    row further, so a tile alone cannot tell which row it sees, but all rows
    with their gaps and ends fit in one place only.

    :param valid mask of the pixels of image that hold data
    :param reach pixels around the offset of the whole image to search for a tile
    :return (list of the offsets (x, y) of the tiles that match, list of the
        middles (x, y) of these tiles, number of tiles)
    """
    height, width = primary_image.shape
    valid = cv2.erode(valid.astype(np.uint8), np.ones((15, 15), np.uint8), borderValue=0)
    image = edges(image) * valid
    primary_image = edges(primary_image)

    # Phase correlation, at half the size, up to a quarter of the image
    half = [cv2.resize(im, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA) for im in (image, primary_image)]
    spectrum = np.fft.rfft2(half[0]) * np.conj(np.fft.rfft2(half[1]))
    spectrum /= np.abs(spectrum) + 1e-9
    peaks = np.fft.fftshift(np.fft.irfft2(spectrum, s=half[0].shape))
    cy, cx = peaks.shape[0] // 2, peaks.shape[1] // 2
    ry, rx = cy // 2, cx // 2
    peaks = peaks[cy - ry:cy + ry + 1, cx - rx:cx + rx + 1]
    row, col = np.unravel_index(peaks.argmax(), peaks.shape)
    dx, dy = 2 * (int(col) - rx), 2 * (int(row) - ry)

    offsets = []
    places = []
    tiles = 0
    for y in range(max(0, reach - dy), min(height, height - dy - reach) - tile + 1, tile):
        for x in range(max(0, reach - dx), min(width, width - dx - reach) - tile + 1, tile):
            window = (slice(y + dy - reach, y + dy + tile + reach), slice(x + dx - reach, x + dx + tile + reach))
            if not valid[window].all():
                continue
            tiles += 1

            scores = cv2.matchTemplate(image[window], primary_image[y:y + tile, x:x + tile], cv2.TM_CCOEFF_NORMED)
            row, col = np.unravel_index(scores.argmax(), scores.shape)
            if scores[row, col] >= min_score and 0 < row < 2 * reach and 0 < col < 2 * reach:
                offsets.append((dx + col - reach + parabola_peak(scores[row, col - 1:col + 2]),
                                dy + row - reach + parabola_peak(scores[row - 1:row + 2, col])))
                places.append((x + tile / 2, y + tile / 2))

    return offsets, places, tiles

def parabola_peak(scores):
    """Position of the peak between three neighbors, from the middle one"""
    before, peak, after = map(float, scores)
    curve = before - 2 * peak + after
    return (before - after) / (2 * curve) if curve != 0 else 0.0

def edges(image):
    """
    Strength of the edges, against their surroundings. Bands differ in what is
    bright and what is dark, but have most edges in common.
    """
    image = cv2.GaussianBlur(image, (0, 0), 1.5)
    strength = np.sqrt(cv2.magnitude(cv2.Sobel(image, cv2.CV_32F, 1, 0), cv2.Sobel(image, cv2.CV_32F, 0, 1)))
    return strength - cv2.blur(strength, (65, 65))

def read_gray(path):
    """Read an image as one channel of float32"""
    image = imread(path, unchanged=True, anydepth=True).astype(np.float32)
    return cv2.cvtColor(image[:, :, :3], cv2.COLOR_RGB2GRAY) if image.shape[2] >= 3 else image[:, :, 0]

def find_matches(photos, images_path, s2p, max_concurrency=1, max_samples=30):
    """
    Match photos with their primary band photos, until enough of them match.
    The result depends on the order of the photos, and not on the threads.
    :return list of matches, see search_alignment_matrix
    """
    matches = []
    while photos and len(matches) < max_samples:
        # Never more photos than matches are missing. With more of them, the
        # fastest threads would decide which matches count.
        count = max_samples - len(matches)
        batch, photos = photos[:count], photos[count:]
        found = compute_matches(batch, images_path, s2p, max_concurrency, max_samples, seed=0)
        matches += sorted(found, key=lambda m: m['filename'])
    return matches

def search_alignment_matrix(band, images_path, s2p, max_concurrency=1, max_samples=30):
    """
    Search the images of a band for the matrix that moves it onto the primary band.
    :return the best match with its warp_matrix, dimension and score, or None
    """
    return pick_match(compute_matches(band['photos'], images_path, s2p, max_concurrency, max_samples))

def compute_matches(photos, images_path, s2p, max_concurrency, max_samples, seed=None):
    """
    :param seed start the random numbers of the feature matching here for each
        photo. Without it they depend on what the thread did before.
    :return list of the matches with their filename, warp_matrix and dimension, in
        the order in which the threads found them
    """
    matrices = []

    def parallel_compute_homography(p):
        try:
            if len(matrices) >= max_samples:
                # log.INFO("Got enough samples for %s (%s)" % (band['name'], max_samples))
                return

            # Find good matrix candidates for alignment
        
            primary_band_photo = s2p.get(p['filename'])
            if primary_band_photo is None:
                log.WARNING("Cannot find primary band photo for %s" % p['filename'])
                return

            if seed is not None:
                cv2.setRNGSeed(seed)

            warp_matrix, dimension, algo = compute_homography(os.path.join(images_path, p['filename']),
                                                        os.path.join(images_path, primary_band_photo.filename))
            
            if warp_matrix is not None:
                log.INFO("%s --> %s good match" % (p['filename'], primary_band_photo.filename))

                matrices.append({
                    'filename': p['filename'],
                    'warp_matrix': warp_matrix,
                    'eigvals': np.linalg.eigvals(warp_matrix),
                    'dimension': dimension,
                    'algo': algo
                })
            else:
                log.INFO("%s --> %s cannot be matched" % (p['filename'], primary_band_photo.filename))
        except Exception as e:
            log.WARNING("Failed to compute homography for %s: %s" % (p['filename'], str(e)))

    parallel_map(parallel_compute_homography, [{'filename': p.filename} for p in photos], max_concurrency, single_thread_fallback=False)

    return matrices

def pick_match(matches, max_distance=5.0):
    """Pick the match that most of the others agree with, or None without any"""
    return next(iter(rank_matches(matches, max_distance)), None)

def rank_matches(matches, max_distance=5.0):
    """
    Sort the matches, the ones that most of the others agree with first.

    The eigenvalues of a matrix hardly depend on its shift, so they cannot tell
    a match that is one crop row off. The matches that place the image further
    than max_distance pixels from the fewest others come first, and the most
    common eigenvalues decide between these.
    """
    for m1 in matches:
        width, height = m1['dimension']
        grid = np.array([[[x * width, y * height]] for y in (0.25, 0.5, 0.75) for x in (0.25, 0.5, 0.75)])
        m1['position'] = cv2.perspectiveTransform(grid, m1['warp_matrix'].astype(np.float64))

    for m1 in matches:
        acc = np.array([0.0,0.0,0.0])
        for m2 in matches:
            acc += abs(m1['eigvals'] - m2['eigvals'])
        m1['score'] = acc.sum()
        m1['disagree'] = sum(np.linalg.norm(m1['position'] - m2['position'], axis=2).mean() > max_distance for m2 in matches)

    return sorted(matches, key=lambda m: (m['disagree'], m['score']))

def compute_homography(image_filename, align_image_filename):
    try:
        # Convert images to grayscale if needed
        image = imread(image_filename, unchanged=True, anydepth=True)
        if image.shape[2] == 3:
            image_gray = to_8bit(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY))
        else:
            image_gray = to_8bit(image[:,:,0])

        max_dim = max(image_gray.shape)
        if max_dim <= 320:
            log.WARNING("Small image for band alignment (%sx%s), this might be tough to compute." % (image_gray.shape[1], image_gray.shape[0]))

        align_image = imread(align_image_filename, unchanged=True, anydepth=True)
        if align_image.shape[2] == 3:
            align_image_gray = to_8bit(cv2.cvtColor(align_image, cv2.COLOR_BGR2GRAY))
        else:
            align_image_gray = to_8bit(align_image[:,:,0])

        def compute_using(algorithm):
            try:
                h = algorithm(image_gray, align_image_gray)
            except Exception as e:
                log.WARNING("Cannot compute homography: %s" % str(e))
                return None, (None, None)

            if h is None:
                return None, (None, None)

            det = np.linalg.det(h)
            
            # Check #1 homography's determinant will not be close to zero
            if abs(det) < 0.25:
                return None, (None, None)

            # Check #2 the ratio of the first-to-last singular value is sane (not too high)
            svd = np.linalg.svd(h, compute_uv=False)
            if svd[-1] == 0:
                return None, (None, None)
            
            ratio = svd[0] / svd[-1]
            if ratio > 100000:
                return None, (None, None)

            return h, (align_image_gray.shape[1], align_image_gray.shape[0])
        
        warp_matrix = None
        dimension = None
        algo = None

        if max_dim > 320:
            algo = 'feat'
            result = compute_using(find_features_homography)
            
            if result[0] is None:
                algo = 'ecc'
                log.INFO("Can't use features matching, will use ECC (this might take a bit)")
                result = compute_using(find_ecc_homography)
                if result[0] is None:
                    algo = None

        else: # ECC only for low resolution images
            algo = 'ecc'
            log.INFO("Using ECC (this might take a bit)")
            result = compute_using(find_ecc_homography)
            if result[0] is None:
                algo = None
        
        warp_matrix, dimension = result
        if warp_matrix is not None and image_gray.shape != align_image_gray.shape:
            # The match runs on the band grid, while align_image scales the band to the main grid first.
            # cv2.resize maps pixel centers, so each axis carries a half-pixel offset.
            sx = align_image_gray.shape[1] / image_gray.shape[1]
            sy = align_image_gray.shape[0] / image_gray.shape[0]
            scale = np.array([[sx, 0, (sx - 1) / 2],
                              [0, sy, (sy - 1) / 2],
                              [0, 0, 1]], dtype=np.float64)
            warp_matrix = scale @ warp_matrix @ np.linalg.inv(scale)
        return warp_matrix, dimension, algo

    except Exception as e:
        log.WARNING("Compute homography: %s" % str(e))
        return None, (None, None), None

def find_ecc_homography(image_gray, align_image_gray, number_of_iterations=1000, termination_eps=1e-8, start_eps=1e-4):
    pyramid_levels = 0
    h,w = image_gray.shape
    max_dim = max(h, w)
    downscale = 0

    max_size = 2048
    while max_dim / (2**downscale) > max_size:
        downscale += 1

    if downscale > 0:
        f = 1 / (2**downscale)
        image_gray = cv2.resize(image_gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        h,w = image_gray.shape

    min_dim = min(h, w)

    while min_dim > 300:
        min_dim /= 2.0
        pyramid_levels += 1
    
    log.INFO("Pyramid levels: %s" % pyramid_levels)
    
    # Quick check on size
    if align_image_gray.shape != image_gray.shape:
        align_image_gray = to_8bit(align_image_gray)
        image_gray = to_8bit(image_gray)

        fx = image_gray.shape[1]/align_image_gray.shape[1]
        fy = image_gray.shape[0]/align_image_gray.shape[0]

        align_image_gray = cv2.resize(align_image_gray, None, 
                        fx=fx, 
                        fy=fy,
                        interpolation=(cv2.INTER_AREA if (fx < 1.0 and fy < 1.0) else cv2.INTER_LANCZOS4))

    # Build pyramids
    image_gray_pyr = [image_gray]
    align_image_pyr = [align_image_gray]

    for level in range(pyramid_levels):
        image_gray_pyr[0] = to_8bit(image_gray_pyr[0], force_normalize=True)
        image_gray_pyr.insert(0, cv2.resize(image_gray_pyr[0], None, fx=1/2, fy=1/2,
                                interpolation=cv2.INTER_AREA))
        align_image_pyr[0] = to_8bit(align_image_pyr[0], force_normalize=True)
        align_image_pyr.insert(0, cv2.resize(align_image_pyr[0], None, fx=1/2, fy=1/2,
                                interpolation=cv2.INTER_AREA))

    # Define the motion model, scale the initial warp matrix to smallest level
    warp_matrix = np.eye(3, 3, dtype=np.float32)

    for level in range(pyramid_levels+1):
        ig = gradient(gaussian(image_gray_pyr[level]))
        aig = gradient(gaussian(align_image_pyr[level]))

        if level == pyramid_levels and pyramid_levels == 0:
            eps = termination_eps
        else:
            eps = start_eps - ((start_eps - termination_eps) / (pyramid_levels)) * level
    
        # Define termination criteria
        criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT,
                number_of_iterations, eps)

        try:
            log.INFO("Computing ECC pyramid level %s" % level)
            _, warp_matrix = cv2.findTransformECC(ig, aig, warp_matrix, cv2.MOTION_HOMOGRAPHY, criteria, inputMask=None, gaussFiltSize=9)
        except Exception as e:
            if level != pyramid_levels:
                log.INFO("Could not compute ECC warp_matrix at pyramid level %s, resetting matrix" % level)
                warp_matrix = np.eye(3, 3, dtype=np.float32)
            else:
                raise e

        if level != pyramid_levels: 
            warp_matrix = warp_matrix * np.array([[1,1,2],[1,1,2],[0.5,0.5,1]], dtype=np.float32)

    if downscale > 0:
        return warp_matrix * (np.array([[1,1,2],[1,1,2],[0.5,0.5,1]], dtype=np.float32) ** downscale)
    else:
        return warp_matrix


def find_features_homography(image_gray, align_image_gray, feature_retention=0.7, min_match_count=10):

    # Detect SIFT features and compute descriptors.
    detector = cv2.SIFT_create(edgeThreshold=10, contrastThreshold=0.1)

    h,w = image_gray.shape
    max_dim = max(h, w)
    downscale = 0

    max_size = 4096
    while max_dim / (2**downscale) > max_size:
        downscale += 1
    
    if downscale > 0:
        f = 1 / (2**downscale)
        image_gray = cv2.resize(image_gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        h,w = image_gray.shape

    if align_image_gray.shape != image_gray.shape:
        fx = image_gray.shape[1]/align_image_gray.shape[1]
        fy = image_gray.shape[0]/align_image_gray.shape[0]

        align_image_gray = cv2.resize(align_image_gray, None, 
                        fx=fx, 
                        fy=fy,
                        interpolation=(cv2.INTER_AREA if (fx < 1.0 and fy < 1.0) else cv2.INTER_LANCZOS4))

    kp_image, desc_image = detector.detectAndCompute(image_gray, None)
    kp_align_image, desc_align_image = detector.detectAndCompute(align_image_gray, None)

    # Match
    FLANN_INDEX_KDTREE = 1
    index_params = dict(algorithm=FLANN_INDEX_KDTREE, trees=5)
    search_params = dict(checks=50)

    flann = cv2.FlannBasedMatcher(index_params, search_params)
    try:
        matches = flann.knnMatch(desc_image, desc_align_image, k=2)
    except Exception as e:
        return None

    # Filter good matches following Lowe's ratio test
    good_matches = []
    for m, n in matches:
        if m.distance < feature_retention * n.distance:
            good_matches.append(m)

    matches = good_matches

    if len(matches) < min_match_count:
        return None

    # Debug
    # imMatches = cv2.drawMatches(im1, kp_image, im2, kp_align_image, matches, None)
    # cv2.imwrite("matches.jpg", imMatches)

    # Extract location of good matches
    points_image = np.zeros((len(matches), 2), dtype=np.float32)
    points_align_image = np.zeros((len(matches), 2), dtype=np.float32)

    for i, match in enumerate(matches):
        points_image[i, :] = kp_image[match.queryIdx].pt
        points_align_image[i, :] = kp_align_image[match.trainIdx].pt

    # Find homography
    h, _ = cv2.findHomography(points_image, points_align_image, cv2.RANSAC)
    if h is None:
        return None
    
    if downscale > 0:
        return h * (np.array([[1,1,2],[1,1,2],[0.5,0.5,1]], dtype=np.float32) ** downscale)
    else:
        return h

def gradient(im, ksize=5):
    im = local_normalize(im)
    grad_x = cv2.Sobel(im,cv2.CV_32F,1,0,ksize=ksize)
    grad_y = cv2.Sobel(im,cv2.CV_32F,0,1,ksize=ksize)
    grad = cv2.addWeighted(np.absolute(grad_x), 0.5, np.absolute(grad_y), 0.5, 0)
    return grad

def local_normalize(im):
    width, _ = im.shape
    disksize = int(width/5)
    if disksize % 2 == 0:
        disksize = disksize + 1
    footprint = disk(disksize)
    im = rank.equalize(im, footprint=footprint)
    return im


def align_image(image, warp_matrix, dimension):
    image = resize_match(image, dimension)

    if warp_matrix.shape == (3, 3):
        return cv2.warpPerspective(image, warp_matrix, dimension)
    else:
        return cv2.warpAffine(image, warp_matrix, dimension)


def to_8bit(image, force_normalize=False):
    if not force_normalize and image.dtype == np.uint8:
        return image

    # Convert to 8bit
    try:
        data_range = np.iinfo(image.dtype)
        min_value = 0
        value_range = float(data_range.max) - float(data_range.min)
    except ValueError:
        # For floats use the actual range of the image values
        min_value = float(image.min())
        value_range = float(image.max()) - min_value

    image = image.astype(np.float32)
    image -= min_value
    image *= 255.0 / value_range
    np.around(image, out=image)
    image[image > 255] = 255
    image[image < 0] = 0
    image = image.astype(np.uint8)

    return image


def resize_match(image, dimension):
    h, w = image.shape[0], image.shape[1]
    mw, mh = dimension

    if w != mw or h != mh:
        image = cv2.resize(image, dimension,
                interpolation=(cv2.INTER_AREA if (mw < w and mh < h) else cv2.INTER_LANCZOS4))

    return image
