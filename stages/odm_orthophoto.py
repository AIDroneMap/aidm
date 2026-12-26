import os

from modules import io
from modules import log
from modules import system
from modules import context
from modules import types
from modules import gsd
from modules import orthophoto
from modules.osfm import is_submodel
from modules.concurrency import get_max_memory_mb
from modules.cutline import compute_cutline
from modules import pseudogeo
from modules.multispectral import get_primary_band_name


class ODMOrthoPhotoStage(types.ODM_Stage):
    writes = ["odm_orthophoto", "orthophoto_tiles"]

    def process(self, args, outputs):
        tree = outputs['tree']
        reconstruction = outputs['reconstruction']

        # define paths and create working directories
        system.mkdir_p(tree.odm_orthophoto)

        if args.skip_orthophoto:
            log.WARNING("--skip-orthophoto is set, no orthophoto will be generated")
            return

        if not io.file_exists(tree.odm_orthophoto_tif) or self.rerun():

            resolution = gsd.cap_resolution(args.orthophoto_resolution, tree.opensfm_reconstruction,
                                            ignore_gsd=args.ignore_gsd,
                                            ignore_resolution=(not reconstruction.is_georeferenced()) and args.ignore_gsd,
                                            has_gcp=reconstruction.has_gcp())

            # odm_orthophoto definitions
            ortho = tree.odm_orthophoto_render
            options = []

            models = []

            if args.use_3dmesh:
                base_dir = tree.odm_texturing
            else:
                base_dir = tree.odm_25dtexturing
                
            model_file = tree.odm_textured_model_obj

            if reconstruction.multi_camera:
                for band in reconstruction.multi_camera:
                    primary = band['name'] == get_primary_band_name(reconstruction.multi_camera, args.primary_band)
                    subdir = ""
                    if not primary:
                        subdir = band['name'].lower()
                    models.append(os.path.join(base_dir, subdir, model_file))
                options += ['-bands', ','.join([b['name'] for b in reconstruction.multi_camera])]

                # If a RGB band is present, 
                # use bit depth of the first non-RGB band
                depth_idx = None
                all_bands = [b['name'].lower() for b in reconstruction.multi_camera]
                for b in ['rgb', 'redgreenblue']:
                    if b in all_bands:
                        for idx in range(len(all_bands)):
                            if all_bands[idx] != b:
                                depth_idx = idx
                                break
                        break
                
                if depth_idx is not None:
                    options += ['-outputDepthIdx', depth_idx]
            else:
                models.append(os.path.join(base_dir, model_file))

                # Perform edge inpainting on georeferenced RGB datasets
                if reconstruction.is_georeferenced():
                    options += ['-inpaintThreshold', '1.0']

                # Thermal dataset with single band
                if reconstruction.photos[0].band_name.upper() == "LWIR":
                    options += ['-bands', 'lwir']

            if reconstruction.is_georeferenced():
                orthophoto_vars = orthophoto.get_orthophoto_vars(args)
                options += ['-utm_north_offset', reconstruction.georef.utm_north_offset,
                            '-utm_east_offset', reconstruction.georef.utm_east_offset,
                            '-a_srs', reconstruction.georef.proj4()]
                for k in orthophoto_vars:
                    options += ['-co', '%s=%s' % (k, orthophoto_vars[k])]
                ortho = tree.odm_orthophoto_tif # Render directly to final file

            # run odm_orthophoto
            log.INFO('Creating GeoTIFF')
            system.run([context.odm_orthophoto_path,
                        '-inputFiles', ','.join(models),
                        '-logFile', tree.odm_orthophoto_log,
                        '-outputFile', ortho,
                        '-resolution', 1.0 / (resolution/100.0),
                        '-verbose',
                        '-outputCornerFile', tree.odm_orthophoto_corners] +
                        options +
                        ['--config', 'GDAL_CACHEMAX', get_max_memory_mb() * 1024 * 1024],
                       env_vars={'OMP_NUM_THREADS': args.max_concurrency})

            # Create georeferenced GeoTiff
            if reconstruction.is_georeferenced():
                bounds_file_path = os.path.join(tree.odm_georeferencing, 'odm_georeferenced_model.bounds.gpkg')
                    
                # Cutline computation, before cropping
                # We want to use the full orthophoto, not the cropped one.
                submodel_run = is_submodel(tree.opensfm)
                if args.orthophoto_cutline:
                    cutline_file = os.path.join(tree.odm_orthophoto, "cutline.gpkg")

                    compute_cutline(tree.odm_orthophoto_tif, 
                                    bounds_file_path,
                                    cutline_file,
                                    args.max_concurrency,
                                    scale=0.25)
                    
                    if submodel_run:
                        orthophoto.compute_mask_raster(tree.odm_orthophoto_tif, cutline_file, 
                                            os.path.join(tree.odm_orthophoto, "odm_orthophoto_cut.tif"),
                                            blend_distance=20, only_max_coords_feature=True)
                    else:
                        log.INFO("Not a submodel run, skipping mask raster generation")

                orthophoto.post_orthophoto_steps(args, bounds_file_path, tree.odm_orthophoto_tif, tree.orthophoto_tiles, resolution, 
                    reconstruction, tree, not outputs["large"])

                # Generate feathered orthophoto also
                if args.orthophoto_cutline and submodel_run:
                    orthophoto.feather_raster(tree.odm_orthophoto_tif, 
                            os.path.join(tree.odm_orthophoto, "odm_orthophoto_feathered.tif"),
                            blend_distance=20
                        )

            else:
                if io.file_exists(tree.odm_orthophoto_render):
                    pseudogeo.add_pseudo_georeferencing(tree.odm_orthophoto_render)
                    log.INFO("Renaming %s --> %s" % (tree.odm_orthophoto_render, tree.odm_orthophoto_tif))
                    os.replace(tree.odm_orthophoto_render, tree.odm_orthophoto_tif)
                    if orthophoto.is_reflectance_job(args, reconstruction):
                        orthophoto.set_nodata_value(tree.odm_orthophoto_tif, 0)
                else:
                    log.WARNING("Could not generate an orthophoto (it did not render)")
        else:
            log.WARNING('Found a valid orthophoto in: %s' % tree.odm_orthophoto_tif)

        if io.file_exists(tree.odm_orthophoto_render):
            os.remove(tree.odm_orthophoto_render)
