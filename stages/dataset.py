import os
import json

from modules import context
from modules import get_image_size
from modules import image_files
from modules import io
from modules import multispectral
from modules import types
from modules.photo import PhotoCorruptedException, PhotoUnsupportedException, sanitize_band_name
from modules import log
from modules import system
from modules.geo import GeoFile
from modules.osfm import is_submodel
from shutil import copyfile
from modules import progress
from modules import boundary
from modules.config import processopts
from modules.journal import write_atomic
from modules import ai
from modules.skyremoval.skyfilter import SkyFilter
from modules.bgfilter import BgFilter
from modules.concurrency import parallel_map, max_workers_for_memory
from modules.video.video2dataset import Video2Dataset, extract_subtitles, video_gives_frames

def save_images_database(photos, database_file):
    with open(database_file, 'w') as f:
        f.write(json.dumps([p.__dict__ for p in photos]))
    
    log.INFO("Wrote images database: %s" % database_file)

def load_images_database(database_file, images_dir=None):
    # Empty is used to create types.ODM_Photo class
    # instances without calling __init__
    class Empty:
        pass

    result = []

    log.INFO("Loading images database: %s" % database_file)

    try:
        with open(database_file, 'r', encoding='utf-8') as f:
            photos_json = json.load(f)
    except (OSError, ValueError) as e:
        raise system.ExitException("Cannot read saved photo list %s: %s" % (database_file, str(e)))
    if not isinstance(photos_json, list):
        raise system.ExitException("Cannot read saved photo list %s: expected a list" % database_file)
    for photo_json in photos_json:
        if not isinstance(photo_json, dict):
            raise system.ExitException("Cannot read saved photo list %s: expected an object entry" % database_file)
        p = Empty()
        for k in photo_json:
            setattr(p, k, photo_json[k])
        p.__class__ = types.ODM_Photo
        if isinstance(getattr(p, 'band_name', None), str):
            p.band_name = sanitize_band_name(p.band_name)
        # Later stages read .tif/.tiff photos with GDAL, even when images.json already exists
        if images_dir is not None and isinstance(getattr(p, 'filename', None), str):
            photo_path = os.path.join(images_dir, p.filename)
            if os.path.isfile(photo_path):
                try:
                    get_image_size.check_tiff(photo_path)
                except get_image_size.NotATiffError as e:
                    log.WARNING("%s will not be used: %s" % (os.path.basename(p.filename), str(e)))
                    continue
        result.append(p)

    return result

def check_names(names, what, hint=""):
    """
    Raise ExitException if the compiled tools cannot open files with these names
    :param what the files as the message calls them, such as "photos"
    :param hint what else the user has to do
    """
    names = sorted(n for n in names if not system.compiled_tools_can_open(n))
    if names:
        more = len(names) - image_files.NAMES_IN_LOG
        raise system.ExitException(
            "Cannot use %s of the %s: %s%s. Their names hold letters outside a to z, such as accents, and the "
            "programs that make the point cloud and the textures cannot open such files on this Windows system. "
            "Rename them with only plain letters (a to z, no accents), digits and common signs, and try again.%s"
            % (len(names), what, ", ".join(names[:image_files.NAMES_IN_LOG]), " and %s more" % more if more > 0 else "", hint)
        )

def opens_photos_by_name(args, split=False):
    """Does the run get to the first stage whose program fails on a name that compiled_tools_can_open() refuses?"""
    if split:
        first = "split" # It runs every stage on the submodels
    else:
        first = "mvs_texturing" if args.fast_orthophoto else "openmvs"
    return processopts.index(args.rerun or args.end_with) >= processopts.index(first)

def check_photo_names(photos, args):
    """Raise ExitException if a compiled tool cannot open a photo that this run uses"""
    if all(system.compiled_tools_can_open(p.filename) for p in photos):
        return

    # Leave out what the job leaves out: redundant and incomplete bands, and in a split job photos without a position
    used = types.ODM_Reconstruction(photos)
    groups_file = args.split_image_groups if 'split_image_groups_is_set' in args else os.path.join(args.project_path, "image_groups.txt")
    has_groups = os.path.isfile(groups_file)
    split = has_groups or (len(used.photos) > args.split and used.has_mostly_geotagged_photos())
    if split and used.has_mostly_geotagged_photos():
        used.leave_out_photos_without_position(args.primary_band)

    if opens_photos_by_name(args, split):
        check_names([p.filename for p in used.photos], "photos", " Change the names in a geo or GCP file too.")

class ODMLoadDatasetStage(types.ODM_Stage):
    writes = ["images.json", "img_list.txt",
              "odm_georeferencing/coords.txt",
              "odm_georeferencing/gcp_list_utm.txt",
              "odm_georeferencing/odm_georeferencing_model_geo.txt",
              "odm_georeferencing/proj.txt",
              ".video-frames-*",
              "images/*_mask.png.tmp", "images/*.srt.tmp"]

    def discard(self):
        super().discard()

        # frames.json is written after the last video frame. Without it, the
        # frames in the images folder are what a stopped extraction left there.
        images_dir = self.path("images")
        if os.path.isdir(images_dir) and image_files.listed_frames(images_dir) is None:
            for frame in image_files.video_frames(images_dir):
                os.remove(os.path.join(images_dir, frame))

    def pass_over(self, args, outputs):
        # Loads what the stage saved
        self.process(args, outputs)

    def process(self, args, outputs):
        outputs['start_time'] = system.now_raw()
        tree = types.ODM_Tree(args.project_path, args.gcp, args.geo, args.align)
        outputs['tree'] = tree

        if io.file_exists(tree.benchmarking):
            # Delete the previously made file
            try:
                os.remove(tree.benchmarking)
                with open(tree.benchmarking, 'a') as b:
                    b.write('AIDM Benchmarking file created %s\nNumber of Cores: %s\n\n' % (system.now(), context.num_cores))
            except Exception as e:
                log.WARNING("Cannot write benchmark file: %s" % str(e))

        # Get supported images from dir
        def get_images(in_dir):
            entries = os.listdir(in_dir)
            valid, rejects = [], []
            for f in entries:
                if image_files.is_source(f, context.supported_extensions):
                    valid.append(f)
                else:
                    rejects.append(f)
            return valid, rejects

        def search_video_files(in_dir):
            entries = os.listdir(in_dir)
            return [os.path.join(in_dir, f) for f in entries if image_files.is_source(f, context.supported_video_extensions)]

        def find_mask(photo_path, masks):
            (pathfn, ext) = os.path.splitext(os.path.basename(photo_path))
            k = "{}_mask".format(pathfn)
            
            mask = masks.get(k)
            if mask:
                # Spaces are not supported due to OpenSfM's mask_list.txt format reqs
                if not " " in mask:
                    return mask
                else:
                    log.WARNING("Image mask {} has a space. Spaces are currently not supported for image masks.".format(mask))
        


        # get images directory
        images_dir = tree.dataset_raw

        # define paths and create working directories
        system.mkdir_p(tree.odm_georeferencing)

        log.INFO('Loading dataset from: %s' % images_dir)

        # check if we rerun cell or not
        images_database_file = os.path.join(tree.root_path, 'images.json')
        record = image_files.load(tree.root_path)
        # Before the images are read, so that the next start notices a file that comes later
        source_files = image_files.scan(images_dir)
        if not io.file_exists(images_database_file) or self.rerun():
            if not os.path.exists(images_dir):
                raise system.ExitException("There are no images in %s! Make sure that your project path and dataset name is correct. The current is set to: %s" % (images_dir, args.project_path))

            changes = image_files.compare(record, source_files)
            made_masks = dict(record["masks"]) if record is not None else {}

            def remove_made_mask(filename):
                # A mask with another size than the engine recorded is one of the user
                mask = os.path.splitext(filename)[0] + "_mask.png"
                mask_path = os.path.join(images_dir, mask)
                size = made_masks.pop(mask, None)
                if size is not None and image_files.file_size(mask_path) == size:
                    os.remove(mask_path)

            # A mask that the engine made for another image does not fit the new one
            for f in changes.removed + changes.replaced:
                remove_made_mask(f)

            # Check if we need to extract video frames
            frames_db_file = os.path.join(images_dir, image_files.FRAMES_FILENAME)
            videos_changed = changes.has_video()
            # A stop while old frames were removed leaves a list with missing files
            frames_missing = any(not os.path.isfile(os.path.join(images_dir, f)) for f in image_files.video_frames(images_dir))
            extract_again = self.rerun() or videos_changed or frames_missing
            if image_files.listed_frames(images_dir) is None or extract_again:
                video_files = search_video_files(images_dir)

                # If we're re-running the pipeline, and frames have been extracted during a previous run
                # we need to remove those before re-extracting them
                if (len(video_files) > 0 or videos_changed) and os.path.exists(frames_db_file):
                    log.INFO("Re-run, removing previously extracted video frames")
                    for f in image_files.video_frames(images_dir):
                        remove_made_mask(f)
                        fp = os.path.join(images_dir, f)
                        if os.path.isfile(fp):
                            os.remove(fp)

                    # Last, because a stopped extraction is known by the missing list
                    os.remove(frames_db_file)
                
                if len(video_files) > 0:
                    # The frames take the name of their video. A video that cannot be read gives none.
                    if opens_photos_by_name(args):
                        check_names([os.path.basename(f) for f in video_files if video_gives_frames(f)], "videos")

                    log.INFO("Found video files (%s), extracting frames" % len(video_files))

                    for f in video_files:
                        extract_subtitles(f, overwrite=extract_again)

                    try:
                        v2d = Video2Dataset(input=video_files, 
                                            output=images_dir,
                                            max_dimension=args.video_resolution,
                                            limit=args.video_limit)
                        frames = v2d.ProcessVideo()

                        write_atomic(frames_db_file, json.dumps([os.path.basename(f) for f in frames]))
                    except Exception as e:
                        log.WARNING("Could not extract video frames: %s" % str(e))

            files, rejects = get_images(images_dir)
            if files:
                # create ODMPhoto list
                path_files = [os.path.join(images_dir, f) for f in files]

                # Lookup table for masks
                masks = {}
                for r in rejects:
                    (p, ext) = os.path.splitext(r)
                    if p[-5:] == "_mask" and ext.lower() in context.supported_extensions:
                        masks[p] = r
                    
                photos = []
                with open(tree.dataset_list, 'w') as dataset_list:
                    log.INFO("Loading %s images" % len(path_files))
                    for f in path_files:
                        try:
                            p = types.ODM_Photo(f)
                            p.set_mask(find_mask(f, masks))
                            photos.append(p)
                            dataset_list.write(photos[-1].filename + '\n')
                        except PhotoUnsupportedException as e:
                            log.WARNING("%s will not be used: %s" % (os.path.basename(f), str(e)))
                        except PhotoCorruptedException as e:
                            reason = str(e)
                            if reason:
                                log.WARNING("%s seems corrupted and will not be used: %s" % (os.path.basename(f), reason))
                            else:
                                log.WARNING("%s seems corrupted and will not be used" % os.path.basename(f))

                # Check if a geo file is available
                if tree.odm_geo_file is not None and os.path.isfile(tree.odm_geo_file):
                    log.INFO("Found image geolocation file")
                    gf = GeoFile(tree.odm_geo_file)
                    updated = 0
                    for p in photos:
                        entry = gf.get_entry(p.filename)
                        if entry:
                            p.update_with_geo_entry(entry, args.gps_accuracy)
                            p.compute_opk()
                            updated += 1
                    log.INFO("Updated %s image positions" % updated)
                    if not is_submodel(tree.opensfm): # The split job has said it for all photos
                        filenames = {p.filename for p in photos}
                        gf.warn_about_height_unit(filenames)
                        gf.warn_about_values_not_used(filenames, None if 'gps_accuracy_is_set' in args else args.gps_accuracy)
                # Warn if a file path is specified but it does not exist
                elif tree.odm_geo_file is not None and not os.path.isfile(tree.odm_geo_file):
                    log.WARNING("Image geolocation file %s does not exist" % tree.odm_geo_file) 

                # GPSDOP override if we have GPS accuracy information (such as RTK)
                if 'gps_accuracy_is_set' in args:
                    log.INFO("Forcing GPS DOP to %s for all images" % args.gps_accuracy)

                    for p in photos:
                        p.override_gps_dop(args.gps_accuracy)
                
                # Override projection type
                if args.camera_lens != "auto":
                    log.INFO("Setting camera lens to %s for all images" % args.camera_lens)

                    for p in photos:
                        p.override_camera_projection(args.camera_lens)

                # Before the masks, which can take long
                check_photo_names(photos, args)

                # Automatic sky removal
                if args.sky_removal:
                    # For each image that :
                    #  - Doesn't already have a mask, AND
                    #  - Is not nadir (or if orientation info is missing, or if camera lens is fisheye), AND
                    #  - There are no spaces in the image filename (OpenSfM requirement)
                    # Automatically generate a sky mask
                    
                    # Generate list of sky images
                    sky_images = []
                    for p in photos:
                        if p.mask is None and (args.camera_lens in ['fisheye', 'spherical'] or p.camera_projection == 'spherical' or p.pitch is None or (abs(p.pitch) > 20)) and (not " " in p.filename):
                            sky_images.append({'file': os.path.join(images_dir, p.filename), 'p': p})

                    if len(sky_images) > 0:
                        log.INFO("Automatically generating sky masks for %s images" % len(sky_images))
                        model = ai.get_model("skyremoval", "https://github.com/WebODM/ODX/releases/download/v3.7.1/skyremoval.zip", "v1.0.5")
                        if model is not None:
                            sf = SkyFilter(model=model)

                            def parallel_sky_filter(item):
                                try:
                                    mask_file = sf.run_img(item['file'], images_dir)

                                    # Check and set
                                    if mask_file is not None and os.path.isfile(mask_file):
                                        item['p'].set_mask(os.path.basename(mask_file))
                                        log.INFO("Wrote %s" % os.path.basename(mask_file))
                                    else:
                                        log.WARNING("Cannot generate mask for %s" % item['file'])
                                except Exception as e:
                                    log.WARNING("Cannot generate mask for %s: %s" % (item['file'], str(e)))

                            # Each image needs memory in proportion to its size,
                            # so run only as many at once as fit in free memory
                            per_image = max(SkyFilter.memory_per_image(item['p'].width, item['p'].height) for item in sky_images)
                            sky_workers = max_workers_for_memory(per_image, args.max_concurrency)
                            log.INFO("Generating sky masks with %s threads (about %s MB per image)" % (sky_workers, int(per_image / 1024 / 1024)))

                            parallel_map(parallel_sky_filter, sky_images, max_workers=sky_workers)

                            log.INFO("Sky masks generation completed!")
                        else:
                            log.WARNING("Cannot load AI model (you might need to be connected to the internet?)")
                    else:
                        log.INFO("No sky masks will be generated (masks already provided, or images are nadir)")

                # End sky removal

                # Automatic background removal
                if args.bg_removal:
                    # For each image that :
                    #  - Doesn't already have a mask, AND
                    #  - There are no spaces in the image filename (OpenSfM requirement)
                    
                    # Generate list of sky images
                    bg_images = []
                    for p in photos:
                        if p.mask is None and (not " " in p.filename):
                            bg_images.append({'file': os.path.join(images_dir, p.filename), 'p': p})

                    if len(bg_images) > 0:
                        log.INFO("Automatically generating background masks for %s images" % len(bg_images))
                        model = ai.get_model("bgremoval", "https://github.com/WebODM/ODX/releases/download/v3.7.1/u2net.zip", "v2.9.0")
                        if model is not None:
                            bg = BgFilter(model=model)

                            def parallel_bg_filter(item):
                                try:
                                    mask_file = bg.run_img(item['file'], images_dir)

                                    # Check and set
                                    if mask_file is not None and os.path.isfile(mask_file):
                                        item['p'].set_mask(os.path.basename(mask_file))
                                        log.INFO("Wrote %s" % os.path.basename(mask_file))
                                    else:
                                        log.WARNING("Cannot generate mask for %s" % item['file'])
                                except Exception as e:
                                    log.WARNING("Cannot generate mask for %s: %s" % (item['file'], str(e)))

                            parallel_map(parallel_bg_filter, bg_images, max_workers=args.max_concurrency)

                            log.INFO("Background masks generation completed!")
                        else:
                            log.WARNING("Cannot load AI model (you might need to be connected to the internet?)")
                    else:
                        log.INFO("No background masks will be generated (masks already provided)")

                # End bg removal

                # Save image database for faster restart
                save_images_database(photos, images_database_file)

                # Remember the files that the results are made from. After these
                # options, later stages can still hold results of the old images.
                keeps_results = 'rerun_is_set' in args or \
                    ('rerun_from_is_set' in args and self.last_stage().name != args.end_with)
                if record is not None and keeps_results:
                    source_files = record["files"]
                given_masks = set(masks.values())
                made_masks.update({p.mask: image_files.file_size(os.path.join(images_dir, p.mask))
                                   for p in photos if p.mask is not None and p.mask not in given_masks})
                image_files.save(tree.root_path, source_files, made_masks)
            else:
                raise system.ExitException('Not enough supported images in %s' % images_dir)
        else:
            # We have an images database, just load it
            photos = load_images_database(images_database_file, images_dir)
            check_photo_names(photos, args)

            # A project of an older version: remember its images from now on
            if record is None and source_files:
                image_files.save(tree.root_path, source_files, {})

        log.INFO('Found %s usable images' % len(photos))
        log.logger.log_json_images(len(photos))

        # Create reconstruction object
        reconstruction = types.ODM_Reconstruction(photos)
        
        if tree.odm_georeferencing_gcp and not args.use_exif:
            reconstruction.georeference_with_gcp(tree.odm_georeferencing_gcp,
                                                 tree.odm_georeferencing_coords,
                                                 tree.odm_georeferencing_gcp_utm,
                                                 tree.odm_georeferencing_model_txt_geo,
                                                 rerun=self.rerun(), force_gps=args.force_gps)
            if reconstruction.gcp is not None and reconstruction.gcp.only_checkpoints():
                    log.WARNING("Only checkpoints in this GCP file. Enabling --force-gps")
                    args.force_gps = True
        else:
            reconstruction.georeference_with_gps(tree.dataset_raw, 
                                                 tree.odm_georeferencing_coords, 
                                                 tree.odm_georeferencing_model_txt_geo,
                                                 rerun=self.rerun())
        
        reconstruction.save_proj_srs(os.path.join(tree.odm_georeferencing, tree.odm_georeferencing_proj))
        outputs['reconstruction'] = reconstruction

        # Try to load boundaries
        if args.boundary:
            if reconstruction.is_georeferenced():
                outputs['boundary'] = boundary.load_boundary(args.boundary, reconstruction.get_proj_srs())
            else:
                args.boundary = None
                log.WARNING("Reconstruction is not georeferenced, but boundary file provided (will ignore boundary file)")

        # If sfm-algorithm is triangulation, check if photos have OPK
        if args.sfm_algorithm == 'triangulation':
            for p in photos:
                if not p.has_opk():
                    log.WARNING("No omega/phi/kappa angles found in input photos (%s), switching sfm-algorithm to incremental" % p.filename)
                    args.sfm_algorithm = 'incremental'
                    break
        
        # Rolling shutter cannot be done in non-georeferenced datasets
        if args.rolling_shutter and not reconstruction.is_georeferenced():
            log.WARNING("Reconstruction is not georeferenced, disabling rolling shutter correction")
            args.rolling_shutter = False

        # Radiometric calibration needs thermal photos or calibration data.
        # Keep args.radiometric_calibration as requested so options.json matches
        # a repeated run with the same command.
        radiometric_calibration = args.radiometric_calibration
        if radiometric_calibration != "none":
            use_sun_sensor = radiometric_calibration == "camera+sun"
            if not any(multispectral.has_radiometric_calibration(p, use_sun_sensor=use_sun_sensor) for p in photos):
                reason = ("No photo is thermal or carries irradiance, a sun sensor value with a position, "
                          "or calibration coefficients"
                          if use_sun_sensor else
                          "No photo is thermal or carries irradiance or calibration coefficients")
                log.WARNING("%s, disabling --radiometric-calibration %s" % (reason, radiometric_calibration))
                radiometric_calibration = "none"
        outputs['radiometric_calibration'] = radiometric_calibration
        
        # GPS Z offset
        if 'gps_z_offset_is_set' in args:
            # The offset alone is no altitude. Only when no photo has one, all
            # start at the offset.
            shifted = [p for p in photos if p.has_altitude()] or photos
            log.INFO("Adjusting GPS Z offset by %s for %s of %s images" % (args.gps_z_offset, len(shifted), len(photos)))

            for p in shifted:
                p.adjust_z_offset(args.gps_z_offset)
