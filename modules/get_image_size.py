import os
import pillow_jxl # registers .jxl support with Pillow
from PIL import Image
import cv2
import rawpy
from modules import log

Image.MAX_IMAGE_PIXELS = None


class UnsupportedBandCountError(ValueError):
    """Raised when a TIFF holds more than four bands in one file."""


class NotATiffError(ValueError):
    """Raised when a file is named as a TIFF and is something else."""


# How a TIFF and a BigTIFF start, in both byte orders
TIFF_SIGNATURES = (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+")


def _is_named_tiff(file_path):
    return os.path.splitext(file_path)[1].lower() in (".tif", ".tiff")


def check_tiff(file_path):
    """Raise NotATiffError when a file named .tif or .tiff does not start as a TIFF."""
    if _is_named_tiff(file_path):
        with open(file_path, "rb") as f:
            if f.read(4) not in TIFF_SIGNATURES:
                raise NotATiffError("its name ends in %s, but the file is not a TIFF" % os.path.splitext(file_path)[1])


def _tiff_band_count(file_path):
    """Return the band count of a TIFF file using rasterio, or None."""
    if not _is_named_tiff(file_path):
        return None
    import rasterio
    from rasterio.errors import RasterioError
    try:
        with rasterio.open(file_path, driver="GTiff") as src:
            return src.count
    except (RasterioError, OSError):
        # Unreadable TIFFs keep the original reader error.
        return None


def get_image_size(file_path, fallback_on_error=True):
    """
    Return (width, height) for a given img file
    """
    # Later stages read these files with GDAL, which goes by the content
    check_tiff(file_path)

    try:
        if file_path[-4:].lower() in [".dng", ".raw", ".nef"]:
            with rawpy.imread(file_path) as img:
                s = img.sizes
                width, height = s.raw_width, s.raw_height
        else:
            with Image.open(file_path) as img:
                width, height = img.size
    except Exception as e:
        if fallback_on_error:
            log.WARNING("Cannot read %s with image library, fallback to cv2: %s" % (file_path, str(e)))
            img = None
            cv2_error = None
            try:
                img = cv2.imread(file_path)
            except Exception as cv_e:
                cv2_error = cv_e
            if img is None:
                # Only probe band count after both readers failed so good images
                # are never opened again.
                band_count = _tiff_band_count(file_path)
                if band_count is not None and band_count > 4:
                    raise UnsupportedBandCountError(
                        "file has %d bands, and AIDM needs one file for each band" % band_count
                    ) from e
                if cv2_error is not None:
                    raise RuntimeError("%s (cv2: %s)" % (e, cv2_error)) from cv2_error
                raise e
            width = img.shape[1]
            height = img.shape[0]
        else:
            raise e

    return (width, height)