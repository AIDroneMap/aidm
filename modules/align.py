import os
import shutil
import json
import tempfile
import codem
import dataclasses
import pdal
import numpy as np
import rasterio
from rasterio.crs import CRS
from modules import log
from modules import io
from modules import system
from modules.concurrency import get_max_memory

def get_point_cloud_crs(file):
    pipeline = pdal.Pipeline(json.dumps([ file ]))
    metadata = pipeline.quickinfo

    reader_metadata = [val for key, val in metadata.items() if "readers" in key]
    crs = CRS.from_string(reader_metadata[0]["srs"]["horizontal"])
    return str(crs)

def get_raster_crs(file):
    with rasterio.open(file, 'r', driver='GTiff') as f:
        return str(f.crs)

def without_overview_file(file, target_dir):
    """
    A GeoTIFF can name another file that holds its overviews, and GDAL reads
    sidecar files that sit beside the raster. Copy only the raster into
    target_dir and clear any OVERVIEW_FILE tag on the copy.
    :return path of the copy inside target_dir
    """
    out_file = os.path.join(target_dir, "align.tif")
    shutil.copyfile(file, out_file)
    with rasterio.open(out_file, 'r', driver='GTiff') as f:
        has_overview_file = any(k.upper() == 'OVERVIEW_FILE' for k in f.tags(ns='OVERVIEWS'))
    if has_overview_file:
        with rasterio.open(out_file, 'r+', driver='GTiff') as f:
            f.update_tags(ns='OVERVIEWS', OVERVIEW_FILE='')
    return out_file

def reproject_point_cloud(file, out_srs):
    out_file = io.related_file_path(file, postfix="_reprojected_tmp")
    pipeline = pdal.Pipeline(json.dumps([ file, {
        "type": "filters.reprojection",
        "out_srs": out_srs
    }, out_file]))
    pipeline.execute()
    return out_file

def reproject_raster(file, out_srs):
    out_file = io.related_file_path(file, postfix="_reprojected_tmp")
    system.run(['gdalwarp',
                '-t_srs', out_srs,
                file,
                out_file,
                '-if', 'GTiff',
                '--config', 'GDAL_CACHEMAX', '%s%%' % get_max_memory()])
    return out_file

def compute_alignment_matrix(input_laz, align_file, stats_dir):
    if os.path.exists(stats_dir):
        shutil.rmtree(stats_dir)
    os.mkdir(stats_dir)

    # Check if we need to reproject align file
    input_crs = get_point_cloud_crs(input_laz)
    log.INFO("Input CRS: %s" % input_crs)

    _, ext = os.path.splitext(align_file)
    repr_func = None

    if ext.lower() in [".tif"]:
        with rasterio.open(align_file, 'r', driver='GTiff') as f:
            align_crs_obj = f.crs
            align_transform = f.transform
            align_gcps = f.gcps
            align_rpcs = f.rpcs
            align_area_or_point = f.tags().get('AREA_OR_POINT')
        has_transform = not align_transform.is_identity
        has_gcps = bool(align_gcps[0])
        has_rpcs = align_rpcs is not None
        align_crs = str(align_crs_obj)
        # GCPs and RPCs (when reprojecting) work through gdalwarp even without an affine transform
        if (align_crs_obj is None and not has_gcps and not has_rpcs) or (
            not has_transform and not has_gcps and not (has_rpcs and align_crs != input_crs)
        ):
            raise ValueError(
                "Alignment raster %s has no usable position of its own or in a .tfw or .aux.xml file beside it."
                % align_file
            )
        repr_func = reproject_raster
    elif ext.lower() in [".las", ".laz"]:
        align_crs = get_point_cloud_crs(align_file)
        repr_func = reproject_point_cloud
    else:
        log.WARNING("Unsupported alignment file: %s" % align_file)
        return
    
    to_delete = []
    temp_dir = None

    try:
        if repr_func == reproject_raster:
            source_align_file = align_file
            temp_dir = tempfile.mkdtemp(prefix="aidm-align-", dir=stats_dir)
            align_file = without_overview_file(source_align_file, temp_dir)
            # Match the original's effective position by writing whatever differs onto the copy
            with rasterio.open(align_file, 'r', driver='GTiff') as f:
                copy_crs = f.crs
                copy_transform = f.transform
                copy_gcps = f.gcps
                copy_rpcs = f.rpcs
                copy_area_or_point = f.tags().get('AREA_OR_POINT')
            orig_aop = "Point" if align_area_or_point == "Point" else "Area"
            copy_aop = "Point" if copy_area_or_point == "Point" else "Area"
            need_crs = copy_crs != align_crs_obj and align_crs_obj is not None
            need_aop = copy_aop != orig_aop
            need_transform = (copy_transform != align_transform) or need_aop
            need_gcps = not has_transform and has_gcps and copy_gcps != align_gcps
            need_rpcs = not has_transform and has_rpcs and (
                copy_rpcs is None or copy_rpcs.to_dict() != align_rpcs.to_dict()
            )
            if need_crs or need_transform or need_gcps or need_rpcs:
                with rasterio.open(align_file, 'r+', driver='GTiff') as f:
                    if need_crs:
                        f.crs = align_crs_obj
                    if need_aop:
                        f.update_tags(AREA_OR_POINT=orig_aop)
                    if need_transform:
                        f.transform = align_transform
                    if need_gcps:
                        f.gcps = align_gcps
                    if need_rpcs:
                        f.rpcs = align_rpcs
            align_crs = str(align_crs_obj)

        log.INFO("Align CRS: %s" % align_crs)
        if input_crs != align_crs:
            # Reprojection needed
            log.INFO("Reprojecting %s to %s" % (align_file, input_crs))
            align_file = repr_func(align_file, input_crs)
            if temp_dir is None:
                to_delete.append(align_file)

        conf = dataclasses.asdict(codem.CodemRunConfig(align_file, input_laz, OUTPUT_DIR=stats_dir))
        fnd_obj, aoi_obj = codem.preprocess(conf)
        fnd_obj.prep()
        aoi_obj.prep()
        log.INFO("Aligning reconstruction to %s" % align_file)
        log.INFO("Coarse registration...")
        dsm_reg = codem.coarse_registration(fnd_obj, aoi_obj, conf)
        log.INFO("Fine registration...")
        icp_reg = codem.fine_registration(fnd_obj, aoi_obj, dsm_reg, conf)

        app_reg = codem.registration.ApplyRegistration(
            fnd_obj,
            aoi_obj,
            icp_reg.registration_parameters,
            icp_reg.residual_vectors,
            icp_reg.residual_origins,
            conf,
            None,
        )

        reg = app_reg.get_registration_transformation()
        
        # Write JSON to stats folder
        with open(os.path.join(stats_dir, "registration.json"), 'w') as f:
            del dsm_reg.registration_parameters['matrix']
            del icp_reg.registration_parameters['matrix']

            f.write(json.dumps({
                'coarse':  dsm_reg.registration_parameters,
                'fine': icp_reg.registration_parameters,
            }, indent=4))

        matrix = np.fromstring(reg.options['matrix'], dtype=float, sep=' ').reshape((4, 4))
        return matrix
    finally:
        for f in to_delete:
            if os.path.isfile(f):
                os.unlink(f)
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)

def transform_point_cloud(input_laz, a_matrix, output_laz):
    pipe = [
        input_laz,
        {
            'type': 'filters.transformation',
            'matrix': " ".join(list(map(str, a_matrix.flatten()))),
        },
        output_laz,
    ]
    p = pdal.Pipeline(json.dumps(pipe))
    p.execute()

def transform_obj(input_obj, a_matrix, geo_offset, output_obj):
    g_off = np.array([geo_offset[0], geo_offset[1], 0, 0])

    with open(input_obj, 'r') as fin:
        with open(output_obj, 'w') as fout:
            lines = fin.readlines()
            for line in lines:
                if line.startswith("v "):
                    v = np.fromstring(line.strip()[2:] + " 1",  sep=' ', dtype=float)
                    vt = (a_matrix.dot((v + g_off)) - g_off)[:3]
                    fout.write("v " + " ".join(map(str, list(vt))) + '\n')
                else:
                    fout.write(line)