import sys
import os
import shutil
import glob

from modules import log
from modules import io
from modules import system
from modules import context
from modules import gsd
from modules import point_cloud
from modules import types
from modules.utils import get_depthmap_resolution
from modules.osfm import OSFMContext
from modules.journal import remove
from modules import multispectral
from modules import thermal
from modules import nvm
from modules.photo import find_largest_photo

from opensfm.undistort import add_image_format_extension

class ODMOpenSfMStage(types.ODM_Stage):
    writes = ["cameras.json"]
    has_steps = True

    def is_finished(self):
        # A changed option can ask for files that the finished stage did not
        # write. Without them it looks at what it has, as after a finished run.
        octx = OSFMContext(self.path("opensfm"))
        has_stats = self.args.skip_report or os.path.isfile(octx.path("stats", "stats.json"))
        has_sparse = not self.args.fast_orthophoto or \
                     os.path.isfile(octx.path("reconstruction.ply")) or \
                     (self.next_stage is not None and self.next_stage.is_finished())
        return super().is_finished() and has_stats and has_sparse

    def discard(self):
        octx = OSFMContext(self.path("opensfm"))
        if self.journal.has_step("submodels") or os.path.isfile(octx.path("split_done.txt")):
            # The folder belongs to the split stage of a split job
            return
        super().discard()
        octx.discard_unfinished(self.journal)

    def pass_over(self, args, outputs):
        octx = OSFMContext(outputs['tree'].opensfm)
        if self.stop_at_reconstruction(octx):
            return
        self.set_undistorted_size(args, outputs)

    def stop_at_reconstruction(self, octx):
        # If we find a special flag file for split/merge we stop right here
        flag_file = octx.path("split_merge_stop_at_reconstruction.txt")
        if os.path.exists(flag_file):
            log.INFO("Stopping OpenSfM early because we found: %s" % flag_file)
            self.next_stage = None
            return True
        return False

    def set_undistorted_size(self, args, outputs):
        tree = outputs['tree']
        reconstruction = outputs['reconstruction']
        photos = reconstruction.photos

        # Make sure it's capped by the depthmap-resolution arg,
        # since the undistorted images are used for MVS
        outputs['undist_image_max_size'] = max(
            gsd.image_max_size(photos, args.orthophoto_resolution, tree.opensfm_reconstruction, ignore_gsd=args.ignore_gsd, has_gcp=reconstruction.has_gcp()),
            get_depthmap_resolution(args, photos)
        )

    def process(self, args, outputs):
        tree = outputs['tree']
        reconstruction = outputs['reconstruction']
        photos = reconstruction.photos

        if not photos:
            raise system.ExitException('Not enough photos in photos array to start OpenSfM')

        octx = OSFMContext(tree.opensfm, self.journal)
        octx.setup(args, tree.dataset_raw, photos, reconstruction=reconstruction, rerun=self.rerun())
        # Triangulation starts from the angles of every photo
        octx.photos_to_metadata(photos, args.rolling_shutter, args.rolling_shutter_readout, args.gps_accuracy, self.rerun(),
                                horizon_angles=args.sfm_algorithm == 'triangulation')
        self.update_progress(20)
        octx.feature_matching(self.rerun())
        self.update_progress(30)
        octx.create_tracks(self.rerun())
        octx.reconstruct(args.sfm_algorithm, args.rolling_shutter, reconstruction.is_georeferenced() and (not args.sfm_no_partial), self.rerun())
        octx.finish_step("reconstruction")
        octx.extract_cameras(tree.path("cameras.json"), self.rerun())
        self.update_progress(70)

        if self.stop_at_reconstruction(octx):
            return

        # Stats are computed in the local CRS (before geoprojection)
        if not args.skip_report:

            # TODO: this will fail to compute proper statistics if
            # the pipeline is run with --skip-report and is subsequently
            # rerun without --skip-report a --rerun-* parameter (due to the reconstruction.json file)
            # being replaced below. It's an isolated use case.

            octx.export_stats(self.rerun())
        
        self.update_progress(75)

        # We now switch to a geographic CRS
        if reconstruction.is_georeferenced() and (not io.file_exists(tree.opensfm_topocentric_reconstruction) or self.rerun()):
            # Ground control points take the place of the photo positions in the fit of the model
            octx.export_geocoords(reconstruction.georef.proj4(), reconstruction.georef.utm_offset(),
                                  photos=[] if reconstruction.has_gcp() else photos)
            shutil.move(tree.opensfm_reconstruction, tree.opensfm_topocentric_reconstruction)
            shutil.move(tree.opensfm_geocoords_reconstruction, tree.opensfm_reconstruction)
        else:
            log.WARNING("Will skip exporting %s" % tree.opensfm_geocoords_reconstruction)
        
        self.update_progress(80)

        updated_config_flag_file = octx.path('updated_config.txt')

        self.set_undistorted_size(args, outputs)

        if not io.file_exists(updated_config_flag_file) or self.rerun():
            octx.update_config({'undistorted_image_max_size': outputs['undist_image_max_size']})
            octx.touch(updated_config_flag_file)

        # Undistorted images will be used for texturing / MVS

        alignment_info = None
        primary_band_name = None
        largest_photo = None
        undistort_pipeline = []

        def undistort_callback(shot_id, image):
            for func in undistort_pipeline:
                image = func(shot_id, image)
            return image

        def resize_thermal_images(shot_id, image):
            photo = reconstruction.get_photo(shot_id)
            if photo.is_thermal():
                return thermal.resize_to_match(image, largest_photo)
            else:
                return image

        radiometric_calibration = outputs.get('radiometric_calibration', args.radiometric_calibration)

        def radiometric_calibrate(shot_id, image):
            photo = reconstruction.get_photo(shot_id)
            if photo.is_thermal():
                return thermal.dn_to_temperature(photo, image, tree.dataset_raw)
            else:
                return multispectral.dn_to_reflectance(photo, image, use_sun_sensor=radiometric_calibration == "camera+sun")


        def align_to_primary_band(shot_id, image):
            photo = reconstruction.get_photo(shot_id)

            # No need to align if requested by user
            if args.skip_band_alignment:
                return image

            # No need to align primary
            if photo.band_name == primary_band_name:
                return image

            align = alignment_info.get(photo.band_name)
            if align is not None:
                return align(photo, image)
            else:
                log.WARNING("Cannot align %s, no alignment matrix could be computed. Band alignment quality might be affected." % (shot_id))
                return image

        if reconstruction.multi_camera:
            largest_photo = find_largest_photo([p for p in photos])
            undistort_pipeline.append(resize_thermal_images)

        if radiometric_calibration != "none":
            undistort_pipeline.append(radiometric_calibrate)
        
        image_list_override = None

        if reconstruction.multi_camera:
            
            # Undistort only secondary bands
            primary_band_name = multispectral.get_primary_band_name(reconstruction.multi_camera, args.primary_band)
            image_list_override = [os.path.join(tree.dataset_raw, p.filename) for p in photos if p.band_name.lower() != primary_band_name.lower()]

            # We backup the original reconstruction.json, tracks.csv
            # then we augment them by duplicating the primary band
            # camera shots with each band, so that exports, undistortion,
            # etc. include all bands
            # We finally restore the original files later

            added_shots_file = octx.path('added_shots_done.txt')
            s2p, p2s = None, None

            if not io.file_exists(added_shots_file) or self.rerun():
                s2p, p2s = multispectral.compute_band_maps(reconstruction.multi_camera, primary_band_name)
                
                if not args.skip_band_alignment:
                    alignment_info = multispectral.compute_band_alignment(reconstruction.multi_camera, primary_band_name, tree.dataset_raw, s2p, max_concurrency=args.max_concurrency)
                else:
                    log.WARNING("Skipping band alignment")
                    alignment_info = {}
                    
                log.INFO("Adding shots to reconstruction")
                
                octx.backup_reconstruction()
                octx.add_shots_to_reconstruction(p2s)
                octx.touch(added_shots_file)

            undistort_pipeline.append(align_to_primary_band)

        octx.convert_and_undistort(outputs['undist_image_max_size'], self.rerun(), undistort_callback, image_list_override)

        self.update_progress(95)

        if reconstruction.multi_camera:
            octx.restore_reconstruction_backup()

            # Undistort primary band and write undistorted 
            # reconstruction.json, tracks.csv
            octx.convert_and_undistort(outputs['undist_image_max_size'], self.rerun(), undistort_callback, runId='primary')

        if not io.file_exists(tree.opensfm_reconstruction_nvm) or self.rerun():
            octx.run('export_visualsfm --points')
        else:
            log.WARNING('Found a valid OpenSfM NVM reconstruction file in: %s' %
                            tree.opensfm_reconstruction_nvm)
        
        if reconstruction.multi_camera:
            log.INFO("Multiple bands found")

            # Write NVM files for the various bands
            for band in reconstruction.multi_camera:
                nvm_file = octx.path("undistorted", "reconstruction_%s.nvm" % band['name'].lower())

                if not io.file_exists(nvm_file) or self.rerun():
                    img_map = {}

                    if primary_band_name is None:
                        primary_band_name = multispectral.get_primary_band_name(reconstruction.multi_camera, args.primary_band)
                    if p2s is None:
                        s2p, p2s = multispectral.compute_band_maps(reconstruction.multi_camera, primary_band_name)
                    
                    for fname in p2s:
                        
                        # Primary band maps to itself
                        if band['name'] == primary_band_name:
                            img_map[add_image_format_extension(fname, 'tif')] = add_image_format_extension(fname, 'tif')
                        else:
                            band_filename = next((p.filename for p in p2s[fname] if p.band_name == band['name']), None)

                            if band_filename is not None:
                                img_map[add_image_format_extension(fname, 'tif')] = add_image_format_extension(band_filename, 'tif')
                            else:
                                log.WARNING("Cannot find %s band equivalent for %s" % (band, fname))

                    nvm.replace_nvm_images(tree.opensfm_reconstruction_nvm, img_map, nvm_file)
                else:
                    log.WARNING("Found existing NVM file %s" % nvm_file)
                    
        # Skip dense reconstruction if necessary and export
        # sparse reconstruction instead
        if args.fast_orthophoto:
            output_file = octx.path('reconstruction.ply')

            if not io.file_exists(output_file) or self.rerun():
                octx.run('export_ply --no-cameras --point-num-views')
            else:
                log.WARNING("Found a valid PLY reconstruction in %s" % output_file)

    def free_disk_space(self, args, outputs):
        octx = OSFMContext(outputs['tree'].opensfm)

        for folder in ["features", "matches", "reports"]:
            # A submodel on another machine has one empty file in its place,
            # and is_submodel() knows it by that
            if not os.path.isfile(octx.path(folder, "empty")):
                remove(octx.path(folder))

        if self.stop_at_reconstruction(octx):
            return

        files = [octx.path("tracks.csv"), octx.recon_backup_file()]
        files += glob.glob(os.path.join(glob.escape(octx.path("undistorted", "depthmaps")), "*.npz"))

        # Keep these if using OpenMVS
        if args.fast_orthophoto:
            files += [octx.path("undistorted", "tracks.csv"),
                      octx.path("undistorted", "reconstruction.json")]

        for f in files:
            remove(f)
