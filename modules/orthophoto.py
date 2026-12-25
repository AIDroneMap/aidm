import os
import threading
from modules import log
from modules import system
from modules.cropper import Cropper
from modules.concurrency import get_max_memory, parallel_map
import math
import numpy as np
import rasterio
import fiona
from edt import edt
from rasterio.transform import Affine, rowcol
from rasterio.windows import Window
import shapely.geometry
from modules import io
from modules.tiles.tiler import generate_orthophoto_tiles
from modules.cogeo import convert_to_cogeo
from modules.utils import add_raster_meta_tags
from osgeo import gdal
from osgeo import ogr


def get_orthophoto_vars(args):
    return {
        'TILED': 'NO' if args.orthophoto_no_tiled else 'YES',
        'COMPRESS': args.orthophoto_compression,
        'PREDICTOR': '2' if args.orthophoto_compression in ['LZW', 'DEFLATE'] else '1',
        'BIGTIFF': 'IF_SAFER',
        'BLOCKXSIZE': 512,
        'BLOCKYSIZE': 512,
        'NUM_THREADS': args.max_concurrency
    }

def _approximate_minmax_without_nodata(orthophoto_file, selected_bands):
    """Compute GDAL's approximate (min, max) per band with nodata=0 hidden."""
    with gdal.config_option("GDAL_PAM_ENABLED", "NO"):
        src_ds = gdal.Open(orthophoto_file, gdal.GA_ReadOnly)
        if src_ds is None:
            raise RuntimeError("Cannot open %s to compute PNG scaling bounds: %s"
                               % (orthophoto_file, gdal.GetLastErrorMsg()))
        try:
            vrt_ds = gdal.GetDriverByName("VRT").CreateCopy("", src_ds)
            if vrt_ds is None:
                raise RuntimeError("Cannot create in-memory VRT for %s: %s"
                                   % (orthophoto_file, gdal.GetLastErrorMsg()))
            try:
                for idx in range(1, vrt_ds.RasterCount + 1):
                    band = vrt_ds.GetRasterBand(idx)
                    if band.GetNoDataValue() == 0:
                        _check_gdal_error(band.DeleteNoDataValue(), "clear", orthophoto_file, idx)
                return [vrt_ds.GetRasterBand(src_idx).ComputeRasterMinMax(1)
                        for src_idx in selected_bands]
            finally:
                vrt_ds = None
        finally:
            src_ds = None


def generate_png(orthophoto_file, output_file=None, outsize=None):
    if output_file is None:
        base, ext = os.path.splitext(orthophoto_file)
        output_file = base + '.png'
    
    # See if we need to select top three bands
    params = []
    scale_bands = []

    try:
        gtif = gdal.Open(orthophoto_file)
        bands = []
        for idx in range(1, gtif.RasterCount+1):
            bands.append(gtif.GetRasterBand(idx).GetColorInterpretation())
        bands = dict(zip(bands, range(1, len(bands)+1)))

        if gtif.RasterCount >= 3:
            red = bands.get(gdal.GCI_RedBand)
            green = bands.get(gdal.GCI_GreenBand)
            blue = bands.get(gdal.GCI_BlueBand)
            if red is None or green is None or blue is None:
                selected_bands = [1, 2, 3]
            else:
                selected_bands = [red, green, blue]
            params.append("-b %s -b %s -b %s" % tuple(selected_bands))
        elif gtif.RasterCount <= 2:
            selected_bands = [1]
            params.append("-b 1")
        else:
            selected_bands = []
        
        alpha = bands.get(gdal.GCI_AlphaBand)
        if alpha is not None:
            params.append("-b %s" % alpha)
        else:
            params.append("-a_nodata 0")

        dtype = gtif.GetRasterBand(1).DataType
        if dtype != gdal.GDT_Byte:
            params.append("-ot Byte")
            # Marked reflectance orthophotos set nodata=0, which causes
            # gdal_translate to exclude valid zero pixels when auto-scaling.
            # Match GDAL's approximate scaling bounds on an unmarked in-memory
            # VRT so previews stay identical without modifying the file.
            has_zero_nodata = _is_float_raster(gtif) and any(
                gtif.GetRasterBand(idx).GetNoDataValue() == 0
                for idx in range(1, gtif.RasterCount + 1)
            )
            if has_zero_nodata:
                scale_bands = selected_bands
            elif gtif.RasterCount >= 3:
                params.append("-scale_1 -scale_2 -scale_3")
            elif gtif.RasterCount <= 2:
                params.append("-scale_1")
        
        gtif = None
    except Exception as e:
        log.WARNING("Cannot read orthophoto information for PNG generation: %s" % str(e))

    if scale_bands:
        bounds = _approximate_minmax_without_nodata(orthophoto_file, scale_bands)
        for out_idx, (lo, hi) in enumerate(bounds, start=1):
            if math.isfinite(lo) and math.isfinite(hi) and hi > lo:
                params.append("-scale_%d %s %s 0 255" % (out_idx, repr(lo), repr(hi)))
            else:
                params.append("-scale_%d" % out_idx)

    if outsize is not None:
        params.append("-outsize %s 0" % outsize)

    system.run('gdal_translate -of png "%s" "%s" %s '
               '-co WORLDFILE=YES '
               '--config GDAL_CACHEMAX %s%% ' % (orthophoto_file, output_file, " ".join(params), get_max_memory()))

def generate_kmz(orthophoto_file, output_file=None, outsize=None):
    if output_file is None:
        base, ext = os.path.splitext(orthophoto_file)
        output_file = base + '.kmz'
    
    # See if we need to select top three bands
    bandparam = ""
    gtif = gdal.Open(orthophoto_file)
    if gtif.RasterCount > 4:
        bandparam = "-b 1 -b 2 -b 3 -a_nodata 0"

    system.run('gdal_translate -of KMLSUPEROVERLAY -co FORMAT=PNG "%s" "%s" %s '
               '--config GDAL_CACHEMAX %s%% ' % (orthophoto_file, output_file, bandparam, get_max_memory()))    

def generate_extent_polygon(orthophoto_file):
    """Function to return the orthophoto extent as a polygon into a gpkg file

    Args:
        orthophoto_file (str): the path to orthophoto file
    """
    base, ext = os.path.splitext(orthophoto_file)
    output_file = base + '_extent.dxf'

    try:
        gtif = gdal.Open(orthophoto_file)
        srs =  gtif.GetSpatialRef()
        geoTransform = gtif.GetGeoTransform()

        # calculate the coordinates
        minx = geoTransform[0]
        maxy = geoTransform[3]
        maxx = minx + geoTransform[1] * gtif.RasterXSize
        miny = maxy + geoTransform[5] * gtif.RasterYSize
        
        # create polygon in wkt format
        poly_wkt = "POLYGON ((%s %s, %s %s, %s %s, %s %s, %s %s))" % (minx, miny, minx, maxy, maxx, maxy, maxx, miny, minx, miny)
        
        # create vector file
        # just the DXF to support AutoCAD users
        # to load the geotiff raster correctly.
        driver = ogr.GetDriverByName("DXF")
        ds = driver.CreateDataSource(output_file)
        layer = ds.CreateLayer("extent", srs, ogr.wkbPolygon)

        # create the feature and set values
        featureDefn = layer.GetLayerDefn()
        feature = ogr.Feature(featureDefn)
        feature.SetGeometry(ogr.CreateGeometryFromWkt(poly_wkt))

        # add feature to layer
        layer.CreateFeature(feature)

        # save and close everything
        feature = None
        ds = None
        gtif = None
        log.INFO("Wrote %s" % output_file)
    except Exception as e:
        log.WARNING("Cannot create extent layer for %s: %s" % (orthophoto_file, str(e)))


def generate_tfw(orthophoto_file):
    base, ext = os.path.splitext(orthophoto_file)
    tfw_file = base + '.tfw'

    try:
        with rasterio.open(orthophoto_file) as ds:
            t = ds.transform
            with open(tfw_file, 'w') as f:
                # rasterio affine values taken by
                # https://mharty3.github.io/til/GIS/raster-affine-transforms/
                f.write("\n".join([str(v) for v in [t.a, t.d, t.b, t.e, t.c, t.f]]) + "\n")
            log.INFO("Wrote %s" % tfw_file)
    except Exception as e:
        log.WARNING("Cannot create .tfw for %s: %s" % (orthophoto_file, str(e)))


FLOAT_DATA_TYPES = (gdal.GDT_Float32, gdal.GDT_Float64)


def _is_float_raster(ds):
    return ds.RasterCount > 0 and all(
        ds.GetRasterBand(idx).DataType in FLOAT_DATA_TYPES
        for idx in range(1, ds.RasterCount + 1)
    )


def is_reflectance_job(args, reconstruction):
    """Return True when radiometric calibration produces reflectance on every band."""
    if args.radiometric_calibration == "none":
        return False
    if not reconstruction.photos:
        return False
    return not any(photo.is_thermal() for photo in reconstruction.photos)


def _check_gdal_error(err, action, raster_path, band_idx):
    if err != gdal.CE_None:
        raise RuntimeError("Cannot %s nodata value on %s band %d: %s"
                           % (action, raster_path, band_idx, gdal.GetLastErrorMsg()))


def set_nodata_value(raster_path, value=0):
    """Set the nodata value on every band of a floating point GeoTIFF."""
    ds = gdal.Open(raster_path, gdal.GA_Update)
    if ds is None:
        raise RuntimeError("Cannot open %s to set nodata value: %s"
                           % (raster_path, gdal.GetLastErrorMsg()))
    try:
        if not _is_float_raster(ds):
            return False
        for idx in range(1, ds.RasterCount + 1):
            _check_gdal_error(ds.GetRasterBand(idx).SetNoDataValue(value), "set", raster_path, idx)
        ds.FlushCache()
        return True
    finally:
        ds = None


def clear_nodata_value(raster_path, value=0):
    """Remove the nodata value when it matches value on a floating point GeoTIFF."""
    ds = gdal.Open(raster_path, gdal.GA_ReadOnly)
    if ds is None:
        raise RuntimeError("Cannot open %s to read nodata value: %s"
                           % (raster_path, gdal.GetLastErrorMsg()))
    try:
        if not _is_float_raster(ds):
            return False
        if not any(ds.GetRasterBand(idx).GetNoDataValue() == value
                   for idx in range(1, ds.RasterCount + 1)):
            return False
    finally:
        ds = None

    ds = gdal.Open(raster_path, gdal.GA_Update)
    if ds is None:
        raise RuntimeError("Cannot open %s to clear nodata value: %s"
                           % (raster_path, gdal.GetLastErrorMsg()))
    try:
        for idx in range(1, ds.RasterCount + 1):
            if ds.GetRasterBand(idx).GetNoDataValue() == value:
                _check_gdal_error(ds.GetRasterBand(idx).DeleteNoDataValue(), "clear", raster_path, idx)
        ds.FlushCache()
        return True
    finally:
        ds = None


def post_orthophoto_steps(args, bounds_file_path, orthophoto_file, orthophoto_tiles_dir, resolution, reconstruction, tree, embed_gcp_meta=False):
    mark_nodata = is_reflectance_job(args, reconstruction)
    # A merged orthophoto from a split job already carries nodata=0 from its
    # feathered submodel inputs. Clear it before cropping, KMZ or tiles so
    # their scaling and masks match an unmarked raster; generate_png matches
    # GDAL's approximate scaling over an unmarked in-memory VRT.
    if mark_nodata and (args.crop > 0 or args.boundary or args.orthophoto_kmz or args.tiles):
        clear_nodata_value(orthophoto_file, 0)

    if args.crop > 0 or args.boundary:
        Cropper.crop(bounds_file_path, orthophoto_file, get_orthophoto_vars(args), keep_original=not args.optimize_disk_space, warp_options=['-dstalpha'])

    if args.orthophoto_png:
        generate_png(orthophoto_file)
        
    if args.orthophoto_kmz:
        generate_kmz(orthophoto_file)

    add_raster_meta_tags(orthophoto_file, reconstruction, tree, embed_gcp_meta=embed_gcp_meta)

    if args.tiles:
        generate_orthophoto_tiles(orthophoto_file, orthophoto_tiles_dir, args.max_concurrency, resolution)

    if mark_nodata:
        set_nodata_value(orthophoto_file, 0)

    if args.cog:
        convert_to_cogeo(orthophoto_file, max_workers=args.max_concurrency, compression=args.orthophoto_compression)

    generate_extent_polygon(orthophoto_file)
    generate_tfw(orthophoto_file)

# compute_mask_raster and feather_raster process windows of about this many
# pixels (plus the blend margin), so their memory does not grow with the
# orthophoto
WINDOW_PIXELS = 4096 * 1024

def processing_windows(rast):
    """
    Windows of about WINDOW_PIXELS px that cover rast, aligned to its blocks.
    They go one row of blocks at a time, left to right (whole strips for an
    untiled raster). Writing them in this order fills the blocks in the order
    of one write of the whole raster, so the GeoTIFF gets the same bytes.
    """
    block_h, block_w = rast.block_shapes[0]
    if block_w >= rast.width:
        win_w = rast.width
        win_h = max(block_h, (WINDOW_PIXELS // rast.width) // block_h * block_h)
    else:
        win_h = block_h
        win_w = max(block_w, (WINDOW_PIXELS // block_h) // block_w * block_w)

    for row in range(0, rast.height, win_h):
        for col in range(0, rast.width, win_w):
            yield Window(col, row, min(win_w, rast.width - col), min(win_h, rast.height - row))

def blended_windows(rast, read, blend_distance):
    """
    Yield (window, bands) for each processing window of rast, where bands come
    from read(window) and the last (alpha) band fades to 0 over blend_distance
    px towards transparent pixels.

    This gives the same bytes as running edt(alpha, black_border=True) on the
    whole raster. A pixel closer than blend_distance to a transparent pixel
    has that pixel inside the window margin, so it gets the same distance.
    A farther pixel gets a distance above blend_distance either way, and so
    the same factor of 1.
    """
    blend = blend_distance > 0 and rast.count >= 4
    margin = int(math.ceil(blend_distance)) + 1 if blend else 0

    for window in processing_windows(rast):
        if not blend:
            yield window, read(window)
            continue

        top = max(0, window.row_off - margin)
        left = max(0, window.col_off - margin)
        bottom = min(rast.height, window.row_off + window.height + margin)
        right = min(rast.width, window.col_off + window.width + margin)
        bands = read(Window(left, top, right - left, bottom - top))

        # One row or column of transparent pixels where the window meets the
        # raster edge, as black_border does. Window edges inside the raster
        # get none: the margin holds the real neighbours.
        pad = ((int(top == 0), int(bottom == rast.height)), (int(left == 0), int(right == rast.width)))
        dist_t = edt(np.pad(bands[-1], pad), black_border=False, parallel=0)

        row = window.row_off - top
        col = window.col_off - left
        dist_t = dist_t[row + pad[0][0]:row + pad[0][0] + window.height, col + pad[1][0]:col + pad[1][0] + window.width]
        bands = bands[:, row:row + window.height, col:col + window.width]

        alpha_band = bands[-1]
        dist_t[dist_t <= blend_distance] /= blend_distance
        dist_t[dist_t > blend_distance] = 1
        np.multiply(alpha_band, dist_t, out=alpha_band, casting="unsafe")

        yield window, bands

def rasterize_shapes(shapes, rast, output_raster):
    """
    Write a single band uint8 GeoTIFF on the grid of rast, with 1 inside shapes
    and 0 outside. GDAL rasterizes it a few rows at a time, so the whole mask
    is never in memory. This is the GDALRasterizeGeometries call that
    rasterio.mask makes (pixel centres, no ALL_TOUCHED), so the pixels match.
    """
    ds = gdal.GetDriverByName("GTiff").Create(output_raster, rast.width, rast.height, 1, gdal.GDT_Byte,
                                              ["TILED=YES", "COMPRESS=DEFLATE", "BIGTIFF=IF_SAFER", "SPARSE_OK=TRUE"])
    if ds is None:
        raise IOError("Cannot create %s: %s" % (output_raster, gdal.GetLastErrorMsg()))
    ds.SetGeoTransform(rast.transform.to_gdal())

    # No spatial reference on either side, so GDAL does not reproject,
    # like rasterio.mask, which assumes the shapes are in the raster CRS
    vector = gdal.GetDriverByName("Memory").Create("", 0, 0, 0, gdal.GDT_Unknown)
    layer = vector.CreateLayer("shapes", geom_type=ogr.wkbUnknown)
    for geom in shapes:
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetGeometry(ogr.CreateGeometryFromWkb(shapely.geometry.shape(geom).wkb))
        layer.CreateFeature(feature)

    # Without GDAL exceptions a failure only shows in the return value. Do not
    # let it pass: an empty mask would make the whole orthophoto transparent.
    if not gdal.Rasterize(ds, vector, burnValues=[1]):
        raise IOError("Cannot rasterize the cutline into %s: %s" % (output_raster, gdal.GetLastErrorMsg()))
    ds = None
    vector = None

def compute_mask_raster(input_raster, vector_mask, output_raster, blend_distance=20, only_max_coords_feature=False):
    if not os.path.exists(input_raster):
        log.WARNING("Cannot mask raster, %s does not exist" % input_raster)
        return
    
    if not os.path.exists(vector_mask):
        log.WARNING("Cannot mask raster, %s does not exist" % vector_mask)
        return

    log.INFO("Computing mask raster: %s" % output_raster)

    with rasterio.open(input_raster, 'r') as rast:
        with fiona.open(vector_mask) as src:
            burn_features = src

            if only_max_coords_feature:
                max_coords_count = 0
                max_coords_feature = None
                for feature in src:
                    if feature is not None:
                        # No complex shapes
                        if len(feature['geometry']['coordinates'][0]) > max_coords_count:
                            max_coords_count = len(feature['geometry']['coordinates'][0])
                            max_coords_feature = feature
                if max_coords_feature is not None:
                    burn_features = [max_coords_feature]
            
            shapes = [feature["geometry"] for feature in burn_features]

            if blend_distance > 0 and rast.count < 4:
                log.WARNING("%s does not have an alpha band, cannot blend cutline!" % input_raster)

            inside_file = io.related_file_path(output_raster, postfix=".inside")
            try:
                rasterize_shapes(shapes, rast, inside_file)

                with rasterio.open(inside_file, 'r') as inside:
                    def read_masked(window):
                        # What rasterio.mask.mask(rast, shapes, nodata=0) does,
                        # for one window
                        out_image = rast.read(window=window, masked=True)
                        out_image.mask = out_image.mask | (inside.read(1, window=window) == 0)
                        return out_image.filled(0)

                    with rasterio.open(output_raster, 'w', BIGTIFF="IF_SAFER", **rast.profile) as dst:
                        dst.colorinterp = rast.colorinterp
                        for window, bands in blended_windows(rast, read_masked, blend_distance):
                            dst.write(bands, window=window)
            finally:
                if os.path.exists(inside_file):
                    os.remove(inside_file)

            return output_raster

def feather_raster(input_raster, output_raster, blend_distance=20):
    if not os.path.exists(input_raster):
        log.WARNING("Cannot feather raster, %s does not exist" % input_raster)
        return

    log.INFO("Computing feather raster: %s" % output_raster)
    
    with rasterio.open(input_raster, 'r') as rast:
        if blend_distance > 0 and rast.count < 4:
            log.WARNING("%s does not have an alpha band, cannot feather raster!" % input_raster)

        with rasterio.open(output_raster, 'w', BIGTIFF="IF_SAFER", **rast.profile) as dst:
            dst.colorinterp = rast.colorinterp
            for window, bands in blended_windows(rast, lambda window: rast.read(window=window), blend_distance):
                dst.write(bands, window=window)

        return output_raster

def block_window(raster, left, bottom, right, top):
    """The window of raster that merge reads for the block with these bounds."""
    return tuple(zip(rowcol(
            raster.transform, left, top, op=round
        ), rowcol(
            raster.transform, right, bottom, op=round
        )))

def window_overlaps(raster, window):
    """True if a boundless read of window can return a nonzero pixel.

    A window outside the raster reads as nodata. When nodata is unset or 0
    that is zero alpha, which no merge pass writes. Any other nodata value
    reads as nonzero, so the raster is kept.
    """
    if raster.nodata not in (None, 0):
        return True
    (row_start, row_stop), (col_start, col_stop) = window
    return row_start < raster.height and row_stop > 0 and \
           col_start < raster.width and col_stop > 0

def merge(input_ortho_and_ortho_cuts, output_orthophoto, orthophoto_vars={}, max_workers=1):
    """
    Based on https://github.com/mapbox/rio-merge-rgba/
    Merge orthophotos around cutlines using a blend buffer.

    Each output block is an independent pure function of its source windows and
    the fixed source ordering, so blocks are processed in parallel. With
    max_workers <= 1 (the default) processing is strictly serial and the output
    is byte-for-byte identical to the original single-threaded loop.

    Args:
        input_ortho_and_ortho_cuts: iterable of (orthophoto_path, cut_path) pairs.
        output_orthophoto: path for the merged output GeoTIFF.
        orthophoto_vars: rasterio profile overrides (TILED, COMPRESS, etc.).
        max_workers: number of parallel worker threads (default 1 = serial).
    Returns:
        The output_orthophoto path, or None if there were no valid inputs.
    """
    inputs = []
    bounds=None

    for o, c in input_ortho_and_ortho_cuts:
        if not io.file_exists(o):
            log.WARNING("%s does not exist. Will skip from merged orthophoto." % o)
            continue
        if not io.file_exists(c):
            log.WARNING("%s does not exist. Will skip from merged orthophoto." % c)
            continue
        inputs.append((o, c))

    if len(inputs) == 0:
        log.WARNING("No input orthophotos, skipping merge.")
        return

    with rasterio.open(inputs[0][0]) as first:
        res = first.res
        dtype = first.dtypes[0]
        profile = first.profile
        num_bands = first.meta['count'] - 1 # minus alpha
        colorinterp = first.colorinterp
        dst_count = first.count

    log.INFO("%s valid orthophoto rasters to merge" % len(inputs))
    sources = [(rasterio.open(o), rasterio.open(c)) for o,c in inputs]

    # scan input files.
    # while we're at it, validate assumptions about inputs
    xs = []
    ys = []
    for src, _ in sources:
        left, bottom, right, top = src.bounds
        xs.extend([left, right])
        ys.extend([bottom, top])
        if src.profile["count"] < 2:
            raise ValueError("Inputs must be at least 2-band rasters")
    dst_w, dst_s, dst_e, dst_n = min(xs), min(ys), max(xs), max(ys)
    # Close the pre-scan handles; they are unused in the parallel block loop.
    for s, c in sources:
        s.close()
        c.close()
    log.INFO("Output bounds: %r %r %r %r" % (dst_w, dst_s, dst_e, dst_n))

    output_transform = Affine.translation(dst_w, dst_n)
    output_transform *= Affine.scale(res[0], -res[1])

    # Compute output array shape. We guarantee it will cover the output
    # bounds completely.
    output_width = int(math.ceil((dst_e - dst_w) / res[0]))
    output_height = int(math.ceil((dst_n - dst_s) / res[1]))

    # Adjust bounds to fit.
    dst_e, dst_s = output_transform * (output_width, output_height)
    log.INFO("Output width: %d, height: %d" % (output_width, output_height))
    log.INFO("Adjusted bounds: %r %r %r %r" % (dst_w, dst_s, dst_e, dst_n))

    profile["transform"] = output_transform
    profile["height"] = output_height
    profile["width"] = output_width
    profile["tiled"] = orthophoto_vars.get('TILED', 'YES') == 'YES'
    profile["blockxsize"] = orthophoto_vars.get('BLOCKXSIZE', 512)
    profile["blockysize"] = orthophoto_vars.get('BLOCKYSIZE', 512)
    profile["compress"] = orthophoto_vars.get('COMPRESS', 'LZW')
    profile["predictor"] = orthophoto_vars.get('PREDICTOR', '2')
    profile["bigtiff"] = orthophoto_vars.get('BIGTIFF', 'IF_SAFER')
    profile.update()

    # create destination file
    with rasterio.open(output_orthophoto, "w", **profile) as dstrast:
        dstrast.colorinterp = colorinterp

        # Each output block is an independent function of its source windows and
        # the source ordering, so blocks can be processed in parallel. GDAL/rasterio
        # datasets are not thread-safe on a single handle, so each worker thread
        # opens its own source handles (thread-local), and writes to the single
        # output dataset are serialized under a lock. With max_workers <= 1,
        # parallel_map runs serially and behavior is identical to the original loop.
        write_lock = threading.Lock()
        tls = threading.local()
        block_windows = [(dst_window, dstrast.window_bounds(dst_window))
                         for _, dst_window in dstrast.block_windows()]
        total_blocks = len(block_windows)
        progress_lock = threading.Lock()
        progress = {"done": 0, "last_pct": -1}

        opened_sources = []
        opened_lock = threading.Lock()
        failures = []

        def get_sources():
            """Return this thread's (ortho, cut) rasterio dataset handles.

            GDAL/rasterio handles are not safe to share across threads, so each
            worker thread lazily opens and caches its own set on first use and
            registers it in opened_sources for cleanup after the parallel run.
            """
            srcs = getattr(tls, "sources", None)
            if srcs is None:
                srcs = [(rasterio.open(o), rasterio.open(c)) for o, c in inputs]
                tls.sources = srcs
                with opened_lock:
                    opened_sources.append(srcs)
            return srcs

        def process_block(item):
            """Compute and write one output block (rasterio Window).

            Runs the naive-copy, feather-blend, and cutline-blend passes into a
            block-local array, then writes it to the shared output dataset under
            write_lock. Updates the shared progress counter (logged at each % increase).

            parallel_map hangs if this raises, so it never does. The first
            error is stored, later blocks are skipped, and merge raises it
            after all workers are done.
            """
            if failures:
                return

            try:
                dst_window, (left, bottom, right, top) = item
                with progress_lock:
                    progress["done"] += 1
                    n = progress["done"]
                    pct = int((n * 100) // total_blocks)
                    if pct > progress["last_pct"]:
                        progress["last_pct"] = pct
                        log.INFO("Orthophoto merge [%d%%]" % pct)

                local_sources = get_sources()

                # Keep only the rasters that can add a pixel to this block.
                # Keep their original order, because later sources overwrite
                # earlier ones.
                orthos = []
                cuts = []
                for src, cut in local_sources:
                    src_window = block_window(src, left, bottom, right, top)
                    if window_overlaps(src, src_window):
                        orthos.append((src, src_window))
                    cut_window = block_window(cut, left, bottom, right, top)
                    if window_overlaps(cut, cut_window):
                        cuts.append((cut, cut_window))

                dst_rows, dst_cols = (dst_window.height, dst_window.width)
                dst_shape = (dst_count, dst_rows, dst_cols)

                dstarr = np.zeros(dst_shape, dtype=dtype)

                # First pass, write all rasters naively without blending
                for src, src_window in orthos:
                    temp = np.zeros(dst_shape, dtype=dtype)
                    temp = src.read(
                        out=temp, window=src_window, boundless=True, masked=False
                    )

                    # pixels without data yet are available to write
                    write_region = np.logical_and(
                        (dstarr[-1] == 0), (temp[-1] != 0)  # 0 is nodata
                    )
                    np.copyto(dstarr, temp, where=write_region)

                    # check if dest has any nodata pixels available
                    if np.count_nonzero(dstarr[-1]) == dst_rows * dst_cols:
                        break

                # Blend every feathered source, even where the block is full.
                for src, src_window in orthos:
                    temp = np.zeros(dst_shape, dtype=dtype)
                    temp = src.read(
                        out=temp, window=src_window, boundless=True, masked=False
                    )

                    where = temp[-1] != 0
                    for b in range(0, num_bands):
                        blended = temp[-1] / 255.0 * temp[b] + (1 - temp[-1] / 255.0) * dstarr[b]
                        np.copyto(dstarr[b], blended, casting='unsafe', where=where)
                    dstarr[-1][where] = 255.0

                # Third pass, write cut rasters
                # blending the cutlines
                for cut, cut_window in cuts:
                    temp = np.zeros(dst_shape, dtype=dtype)
                    temp = cut.read(
                        out=temp, window=cut_window, boundless=True, masked=False
                    )

                    # For each band, average alpha values between
                    # destination raster and cut raster
                    for b in range(0, num_bands):
                        blended = temp[-1] / 255.0 * temp[b] + (1 - temp[-1] / 255.0) * dstarr[b]
                        np.copyto(dstarr[b], blended, casting='unsafe', where=temp[-1]!=0)

                with write_lock:
                    dstrast.write(dstarr, window=dst_window)
            except Exception as e:
                failures.append((item[0], e))

        parallel_map(process_block, block_windows, max_workers)

        # Close all thread-local source handles opened during the parallel run.
        for srcs in opened_sources:
            for s, c in srcs:
                s.close()
                c.close()

    if failures:
        # A partial orthophoto would be taken as done when the stage reruns.
        os.remove(output_orthophoto)
        dst_window, e = failures[0]
        (row_start, row_stop), (col_start, col_stop) = dst_window.toranges()
        raise RuntimeError("Orthophoto merge failed on the block at rows %d to %d, columns %d to %d: %s"
                           % (row_start, row_stop, col_start, col_stop, e)) from e

    return output_orthophoto
