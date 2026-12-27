"""
OpenSfM related utils
"""

import os, shutil, sys, json, argparse, copy, shlex
import yaml
import numpy as np
import pyproj
import rasterio
from pyproj import CRS, Transformer
from scipy import spatial
from modules import io
from modules import get_image_size
from modules import log
from modules import system
from modules import context
from modules import camera
from modules import location
from modules.lean import warn_about_false_heights
from modules.gcp import GCPFile
from modules.journal import remove, write_atomic
from modules.photo import find_largest_photo_dims, find_largest_photo
from opensfm.large import metadataset
from opensfm.large import tools
from opensfm.actions import undistort
from opensfm.dataset import DataSet
from opensfm.types import Reconstruction
from opensfm import report
from modules.multispectral import get_photos_by_band
from modules.gpu import has_gpu
from opensfm import multiview, exif, pygeometry


# The formats of a photo, by their names in GDAL. No build of GDAL has all of them.
PHOTO_DRIVERS = {"AVIF", "BIGGIF", "BMP", "COG", "EXR", "GIF", "GTiff", "HEIF", "JP2OpenJPEG", "JPEG",
                 "JPEGXL", "MEM", "PNG", "PNM", "SGI", "TGA", "WEBP"}

# What the opensfm stage writes in its folder after the reconstruction.
# A split job puts none of these in the folder of a submodel.
AFTER_RECONSTRUCTION = {
    "added_shots_done.txt",
    "camera_mappings.npz",
    "reconstruction.backup.json",
    "reconstruction.backup.json.tmp",
    "reconstruction.geocoords.json",
    "reconstruction.ply",
    "reconstruction.topocentric.json",
    "stats",
    "undistorted",
    "updated_config.txt",
}

# In metres. So wide that a borrowed altitude holds no camera in place
BORROWED_ALTITUDE_STD = 1000.0

def borrow_altitudes(photos):
    """
    Find an altitude for the photos that have a position but no altitude
    :param photos all photos of the job
    :return the altitude of the nearest photo that has one, by file name.
        Empty when no photo has one.
    """
    positioned = [p for p in photos if p.has_geo()]
    known = [p for p in positioned if p.has_altitude()]
    unknown = [p for p in positioned if not p.has_altitude()]
    if not known or not unknown:
        return {}

    def on_unit_sphere(photos):
        # Distances in degrees would be wrong, a degree of longitude is shorter
        lat, lon = np.radians([(p.latitude, p.longitude) for p in photos]).T
        return np.column_stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)])

    _, nearest = spatial.cKDTree(on_unit_sphere(known)).query(on_unit_sphere(unknown))
    return {p.filename: known[i].altitude for p, i in zip(unknown, nearest)}

class OSFMContext:
    def __init__(self, opensfm_project_path, journal=None):
        """
        :param journal RunJournal of the stage that uses this folder, to record
            the features and the matches when they are finished
        """
        self.opensfm_project_path = opensfm_project_path
        self.journal = journal

    def finish_step(self, step):
        if self.journal is not None:
            self.journal.finish_step(step)

    def split_input(self):
        """
        :return what a split job put in this folder, None if this is not a submodel
        """
        if not io.dir_exists(self.opensfm_project_path) or not is_submodel(self.opensfm_project_path):
            return None
        return sorted(set(os.listdir(self.opensfm_project_path)) - AFTER_RECONSTRUCTION)

    def discard_unfinished(self, journal):
        """
        After a stop, delete everything in this folder that the journal does
        not know as finished or as the input of a submodel
        """
        if not io.dir_exists(self.opensfm_project_path):
            return

        # The later steps replace reconstruction.json and keep the original
        # aside. The backup is made from the georeferenced one, so it goes first.
        topocentric = self.path("reconstruction.topocentric.json")
        if io.file_exists(topocentric):
            remove(self.recon_backup_file())
            os.replace(topocentric, self.recon_file())
        elif io.file_exists(self.recon_backup_file()):
            os.replace(self.recon_backup_file(), self.recon_file())

        entries = set(os.listdir(self.opensfm_project_path))
        keep = set(journal.split_input or [])

        # The matches point into the features, so they are worth nothing alone
        features = journal.has_step("features")
        matches = features and journal.has_step("matches")
        reconstruction = journal.has_step("reconstruction")
        if features:
            # setup() reads config.yaml to see if the features still apply
            keep |= {"features", "reports", "config.yaml"}
        if matches:
            keep.add("matches")
        if reconstruction:
            keep |= entries - AFTER_RECONSTRUCTION
        journal.keep_steps(lambda s: (s == "features" and features) or
                                     (s == "matches" and matches) or
                                     (s == "reconstruction" and reconstruction))

        for entry in entries - keep:
            remove(self.path(entry))

    def _check_image_list(self):
        """Raise ExitException when an existing image_list.txt cannot be read as UTF-8 or is empty."""
        list_path = self.path("image_list.txt")
        if not os.path.isfile(list_path):
            return
        try:
            with open(list_path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
        except (OSError, ValueError) as e:
            raise system.ExitException("Cannot read saved photo list %s: %s" % (list_path, str(e)))
        if not any(line.strip() for line in lines):
            raise system.ExitException("Cannot read saved photo list %s: list is empty" % list_path)

    def _open_dataset(self):
        self._check_image_list()
        return DataSet(self.opensfm_project_path)

    def run(self, command):
        self._check_image_list()
        # OpenSfM lets GDAL find the format of a photo that Pillow cannot read
        with rasterio.Env() as env:
            other_drivers = sorted(set(env.drivers()) - PHOTO_DRIVERS)
        env_vars = {"GDAL_SKIP": ",".join(other_drivers)}
        if sys.platform == 'win32':
            # Run opensfm_main.py directly with -X utf8 so OpenSfM runs in UTF-8 mode
            # and its exit code is not dropped by opensfm.bat's endlocal.
            system.run([sys.executable, "-X", "utf8",
                        os.path.join(context.opensfm_path, 'bin', 'opensfm_main.py')]
                       + shlex.split(command) + [self.opensfm_project_path],
                       env_vars=env_vars)
        else:
            system.run('"%s" %s "%s"' %
                       (os.path.join(context.opensfm_path, 'bin', 'opensfm'), command, self.opensfm_project_path),
                       env_vars=env_vars)

    def is_reconstruction_done(self):
        tracks_file = os.path.join(self.opensfm_project_path, 'tracks.csv')
        reconstruction_file = os.path.join(self.opensfm_project_path, 'reconstruction.json')

        return io.file_exists(tracks_file) and io.file_exists(reconstruction_file)

    def create_tracks(self, rerun=False):
        tracks_file = os.path.join(self.opensfm_project_path, 'tracks.csv')
        rs_file = self.path('rs_done.txt')

        if not io.file_exists(tracks_file) or rerun:
            self.run('create_tracks')
        else:
            log.WARNING('Found a valid OpenSfM tracks file in: %s' % tracks_file)

    def reconstruct(self, algorithm='incremental', rolling_shutter_correct=False, merge_partial=False, rerun=False):
        reconstruction_file = os.path.join(self.opensfm_project_path, 'reconstruction.json')
        if not io.file_exists(reconstruction_file) or rerun:
            self.run(f'reconstruct --algorithm {algorithm}')
            if merge_partial:
                self.check_merge_partial_reconstructions()
        else:
            log.WARNING('Found a valid OpenSfM reconstruction file in: %s' % reconstruction_file)

        # Check that a reconstruction file has been created
        if not self.reconstructed():
            raise system.ExitException("The program could not process this dataset using the current settings. "
                            "Check that the images have enough overlap, "
                            "that there are enough recognizable features "
                            "and that the images are in focus. "
                            "The program will now exit.")

        if rolling_shutter_correct:
            rs_file = self.path('rs_done.txt')

            if not io.file_exists(rs_file) or rerun:
                if self.journal is not None:
                    # The correction writes into the features
                    self.journal.keep_steps(lambda s: s not in ("features", "matches"))
                self.run('correct_rolling_shutter')

                log.INFO("Re-running the reconstruction pipeline")

                self.match_features(True)
                self.create_tracks(True)
                self.reconstruct(algorithm=algorithm, rolling_shutter_correct=False, merge_partial=merge_partial, rerun=True)

                self.touch(rs_file)
            else:
                log.WARNING("Rolling shutter correction already applied")

    def check_merge_partial_reconstructions(self):
        if self.reconstructed():
            data = self._open_dataset()
            reconstructions = data.load_reconstruction()
            tracks_manager = data.load_tracks_manager()

            if len(reconstructions) > 1:
                log.WARNING("Multiple reconstructions detected (%s), this might be an indicator that some areas did not have sufficient overlap" % len(reconstructions))
                log.INFO("Attempting merge")

                merged = Reconstruction()
                merged.set_reference(reconstructions[0].reference)

                for ix_r, rec in enumerate(reconstructions):
                    if merged.reference != rec.reference:
                        # Should never happen
                        continue

                    log.INFO("Merging reconstruction %s" % ix_r)

                    for camera in rec.cameras.values():
                        merged.add_camera(camera)

                    for point in rec.points.values():
                        try:
                            new_point = merged.create_point(point.id, point.coordinates)
                            new_point.color = point.color
                        except RuntimeError as e:
                            log.WARNING("Cannot merge shot id %s (%s)" % (shot.id, str(e)))
                            continue

                    for shot in rec.shots.values():
                        merged.add_shot(shot)
                        try:
                            obsdict = tracks_manager.get_shot_observations(shot.id)
                        except RuntimeError:
                            log.WARNING("Shot id %s missing from tracks_manager!" % shot.id)
                            continue
                        for track_id, obs in obsdict.items():
                            if track_id in merged.points:
                                merged.add_observation(shot.id, track_id, obs)

                data.save_reconstruction([merged])

    def setup(self, args, images_path, photos, reconstruction, append_config = [], rerun=False):
        """
        Setup a OpenSfM project
        """
        list_path = os.path.join(self.opensfm_project_path, 'image_list.txt')

        if rerun and io.dir_exists(self.opensfm_project_path):
            shutil.rmtree(self.opensfm_project_path)

        if not io.dir_exists(self.opensfm_project_path):
            system.mkdir_p(self.opensfm_project_path)

        if not io.file_exists(list_path) or rerun:

            if reconstruction.multi_camera:
                photos = get_photos_by_band(reconstruction.multi_camera, args.primary_band)
                if len(photos) < 1:
                    raise Exception("Not enough images in selected band %s" % args.primary_band.lower())
                log.INFO("Reconstruction will use %s images from %s band" % (len(photos), args.primary_band.lower()))
            else:
                photos = reconstruction.photos

            # create file list
            with open(list_path, 'w', encoding='utf-8') as fout:
                for photo in photos:
                    fout.write('%s\n' % os.path.join(images_path, photo.filename))

            has_gps = any(photo.has_geo() for photo in photos)

            # check for image_groups.txt (split-merge)
            image_groups_file = os.path.join(args.project_path, "image_groups.txt")
            if 'split_image_groups_is_set' in args:
                image_groups_file = os.path.abspath(args.split_image_groups)

            if io.file_exists(image_groups_file):
                dst_groups_file = os.path.join(self.opensfm_project_path, "image_groups.txt")
                io.copy(image_groups_file, dst_groups_file)
                log.INFO("Copied %s to %s" % (image_groups_file, dst_groups_file))
        
            # check for cameras
            if args.cameras:
                try:
                    camera_overrides = camera.get_opensfm_camera_models(args.cameras)
                    with open(os.path.join(self.opensfm_project_path, "camera_models_overrides.json"), 'w') as f:
                        f.write(json.dumps(camera_overrides))
                    log.INFO("Wrote camera_models_overrides.json to OpenSfM directory")
                except Exception as e:
                    log.WARNING("Cannot set camera_models_overrides.json: %s" % str(e))

            # Check image masks
            masks = []
            for p in photos:
                if p.mask is not None:
                    masks.append((p.filename, os.path.join(images_path, p.mask)))
            
            if masks:
                log.INFO("Found %s image masks" % len(masks))
                with open(os.path.join(self.opensfm_project_path, "mask_list.txt"), 'w') as f:
                    for fname, mask in masks:
                        f.write("{} {}\n".format(fname, mask))
            
            # Compute feature_process_size
            feature_process_size = 2048 # default

            feature_quality_scale = {
                'ultra': 1.0,
                'high': 0.5,
                'medium': 0.25,
                'low': 0.125,
                'lowest': 0.0625 
            }

            max_dims = find_largest_photo_dims(photos)

            if max_dims is not None:
                w, h = max_dims
                max_dim = max(w, h)
                log.INFO("Maximum photo dimensions: %spx" % str(max_dim))

                lower_limit = 320
                upper_limit = 4480
                megapixels = (w * h) / 1e6
                multiplier = 1
                    
                if megapixels < 2:
                    multiplier = 2
                elif megapixels > 42:
                    multiplier = 0.5
                
                factor = min(1, feature_quality_scale[args.feature_quality] * multiplier)
                feature_process_size = min(upper_limit, max(lower_limit, int(max_dim * factor)))
                log.INFO("Photo dimensions for feature extraction: %ipx" % feature_process_size)
            else:
                log.WARNING("Cannot compute max image dimensions, going with defaults")

            # create config file for OpenSfM
            if args.matcher_neighbors > 0:
                matcher_graph_rounds = 0
                matcher_neighbors = args.matcher_neighbors
            else:
                matcher_graph_rounds = 20
                matcher_neighbors = 0
            
            # Always use matcher-neighbors if less than 4 pictures
            if len(photos) <= 3:
                matcher_graph_rounds = 0
                matcher_neighbors = 3

            config = [
                "report_name: AIDM",
                "report_version: %s" % log.get_version(),
                "report_unit_system: %s" % args.report_units,
                "use_exif_size: no",
                "flann_algorithm: KDTREE", # more stable, faster than KMEANS
                "feature_process_size: %s" % feature_process_size,
                "feature_min_frames: %s" % args.min_num_features,
                "processes: %s" % args.max_concurrency,
                "matching_gps_neighbors: %s" % matcher_neighbors,
                "matching_gps_distance: 0",
                "matching_graph_rounds: %s" % matcher_graph_rounds,
                "optimize_camera_parameters: %s" % ('no' if args.use_fixed_camera_params else 'yes'),
                "undistorted_image_format: tif",
                "bundle_outlier_filtering_type: AUTO",
                "sift_peak_threshold: 0.066",
                "align_orientation_prior: vertical",
                "triangulation_type: ROBUST",
                "retriangulation_ratio: 2",
            ]
            
            if args.matcher_order > 0:
                if not reconstruction.is_georeferenced():
                    config.append("matching_order_neighbors: %s" % args.matcher_order)
                else:
                    log.WARNING("Georeferenced reconstruction, ignoring --matcher-order")

            # The photos of an orbit that aims at its centre share one point on
            # the ground, so the graph pairs them at random. Also pair every
            # photo with the 3 before and the 3 after it by file name. Not when
            # a photo has no position: OpenSfM then pairs it with all others,
            # but only while no other choice of pairs is set.
            if matcher_graph_rounds > 0 and reconstruction.is_georeferenced() and reconstruction.has_geotagged_photos():
                config.append("matching_order_neighbors: 6")

            if args.camera_lens != 'auto':
                config.append("camera_projection_type: %s" % args.camera_lens.upper())

            matcher_type = args.matcher_type
            feature_type = args.feature_type.upper()

            osfm_matchers = {
                "bow": "WORDS",
                "flann": "FLANN",
                "bruteforce": "BRUTEFORCE",
                "hamming": "GPU_HAMMING"
            }

            # GPU acceleration?
            gpu_available = has_gpu(args)

            if matcher_type == "auto":
                if gpu_available and len(photos) >= 32:
                    # Actually slower on small datasets due to training loop
                    log.INFO("Using GPU for image matching")
                    matcher_type = "hamming"
                elif not has_gps:
                    log.INFO("No GPS information, using BOW matching by default (you can override this by setting --matcher-type)")
                    matcher_type = "bow"
                else:
                    matcher_type = "flann"

            if matcher_type == "bow":
                # Cannot use anything other than HAHOG with BOW
                if feature_type != "HAHOG":
                    log.WARNING("Using BOW matching, will use HAHOG feature type, not SIFT")
                    feature_type = "HAHOG"
            
            config.append("matcher_type: %s" % osfm_matchers[matcher_type])
            config.append("feature_type: %s" % feature_type)

            gcp_path = reconstruction.gcp.gcp_path
            if has_gps:
                config.append("use_altitude_tag: yes")
                if not gcp_path and not any(p.has_geo() and p.has_altitude() for p in reconstruction.photos):
                    log.WARNING("No photo with a position has a height, so all cameras start at height 0. "
                                "The heights of the results are relative to the cameras")

            # "auto" fits the cameras to their positions in space, which tells
            # up from down. "orientation_prior" can turn the model upside down.
            # Without any position "auto" would not align the reconstruction.
            if has_gps or gcp_path:
                config.append("align_method: auto")
            else:
                config.append("align_method: orientation_prior")
            
            if args.use_hybrid_bundle_adjustment:
                log.INFO("Enabling hybrid bundle adjustment")
                config.append("bundle_interval: 100")          # Bundle after adding 'bundle_interval' cameras
                config.append("bundle_new_points_ratio: 1.2")  # Bundle when (new points) / (bundled points) > bundle_new_points_ratio
                config.append("local_bundle_radius: 1")        # Max image graph distance for images to be included in local bundle adjustment
                
            if gcp_path:
                config.append("bundle_use_gcp: yes")
                if not args.force_gps:
                    config.append("bundle_use_gps: no")
                else:
                    config.append("bundle_compensate_gps_bias: yes")
                    
                gcp = GCPFile(gcp_path)
                gcp.export_opensfm_json(self.path("ground_control_points.json"), photos)
            
            config = config + append_config

            # write config file
            log.INFO(config)
            config_filename = self.get_config_file_path()
            self.discard_other_features(feature_type)
            write_atomic(config_filename, "\n".join(config))
            
            # Keep a reference_lla.json supplied with a remote submodel
            # (rerun deletes the OpenSfM folder before reaching this line)
            if reconstruction.is_georeferenced():
                if not io.file_exists(self.path("reference_lla.json")):
                    self.write_reference_lla(reconstruction.georef.utm_east_offset, reconstruction.georef.utm_north_offset, reconstruction.georef.proj4())
                else:
                    log.INFO("Keeping existing reference_lla.json")
        else:
            log.WARNING("%s already exists, not rerunning OpenSfM setup" % list_path)

    def discard_other_features(self, feature_type):
        """
        Delete the features kept from a stopped run if they are of another
        type. The type can change with the machine, for example without a GPU.
        """
        if self.journal is None or not self.journal.has_step("features") or \
           "features" in (self.journal.split_input or []):
            return
        with open(self.get_config_file_path()) as f:
            previous = yaml.safe_load(f)
        if previous.get("feature_type") != feature_type:
            log.WARNING("The feature type is now %s, computing the features again" % feature_type)
            self.journal.keep_steps(lambda s: s not in ("features", "matches"))
            remove(self.path("features"))
            remove(self.path("matches"))

    def is_set_up_without_split(self):
        """Did an earlier run set up this project for a job that is not split?"""
        if not io.file_exists(self.get_config_file_path()):
            return False
        with open(self.get_config_file_path()) as f:
            return "submodels_relpath" not in yaml.safe_load(f)

    def get_config_file_path(self):
        return os.path.join(self.opensfm_project_path, 'config.yaml')

    def reconstructed(self):
        if not io.file_exists(self.path("reconstruction.json")):
            return False
        
        with open(self.path("reconstruction.json"), 'r') as f:
            return f.readline().strip() != "[]"

    def extract_metadata(self, rerun=False):
        metadata_dir = self.path("exif")
        if not io.dir_exists(metadata_dir) or rerun:
            self.run('extract_metadata')
    
    def photos_to_metadata(self, photos, rolling_shutter, rolling_shutter_readout, gps_accuracy, rerun=False, horizon_angles=False):
        metadata_dir = self.path("exif")

        if io.dir_exists(metadata_dir) and not rerun:
            log.WARNING("%s already exists, not rerunning photo to metadata" % metadata_dir)
            return
        
        if io.dir_exists(metadata_dir):
            shutil.rmtree(metadata_dir)
        
        os.makedirs(metadata_dir, exist_ok=True)
        
        camera_models = {}
        data = self._open_dataset()

        borrowed_altitudes = borrow_altitudes(photos)
        if borrowed_altitudes:
            names = sorted(borrowed_altitudes)
            log.WARNING("%s of %s photos have a position but no height: %s%s. Each starts at the height of the nearest "
                        "photo that has one, and the reconstruction finds its own. A geo.txt file can give the heights." %
                        (len(names), len(photos), ", ".join(names[:5]), ", ..." if len(names) > 5 else ""))

        for p in photos:
            d = p.to_opensfm_exif(rolling_shutter, rolling_shutter_readout, gps_accuracy, horizon_angles)
            if p.filename in borrowed_altitudes:
                d['gps']['altitude'] = borrowed_altitudes[p.filename]
                d['gps']['altitude_std'] = BORROWED_ALTITUDE_STD
            with open(os.path.join(metadata_dir, "%s.exif" % p.filename), 'w') as f:
                f.write(json.dumps(d, indent=4))

            camera_id = p.camera_id()
            if camera_id not in camera_models:
                camera = exif.camera_from_exif_metadata(d, data)
                camera_models[camera_id] = camera

        # Override any camera specified in the camera models overrides file.
        if data.camera_models_overrides_exists():
            overrides = data.load_camera_models_overrides()
            if "all" in overrides:
                for key in camera_models:
                    camera_models[key] = copy.copy(overrides["all"])
                    camera_models[key].id = key
            else:
                for key, value in overrides.items():
                    camera_models[key] = value
        data.save_camera_models(camera_models)

    def is_feature_matching_done(self):
        features_dir = self.path("features")
        matches_dir = self.path("matches")

        return io.dir_exists(features_dir) and io.dir_exists(matches_dir)

    def feature_matching(self, rerun=False):
        features_dir = self.path("features")
        
        if not io.dir_exists(features_dir) or rerun:
            self.run('detect_features')
        else:
            log.WARNING('Detect features already done: %s exists' % features_dir)
        self.finish_step("features")

        self.match_features(rerun)

    def match_features(self, rerun=False):
        matches_dir = self.path("matches")
        if not io.dir_exists(matches_dir) or rerun:
            self.run('match_features')
        else:
            log.WARNING('Match features already done: %s exists' % matches_dir)
        self.finish_step("matches")

    def align_reconstructions(self, rerun):
        alignment_file = self.path('alignment_done.txt')
        if not io.file_exists(alignment_file) or rerun:
            log.INFO("Aligning submodels...")
            meta_data = metadataset.MetaDataSet(self.opensfm_project_path)
            reconstruction_shots = tools.load_reconstruction_shots(meta_data)
            transformations = tools.align_reconstructions(reconstruction_shots,
                                            tools.partial_reconstruction_name,
                                            False)
            tools.apply_transformations(transformations)

            self.touch(alignment_file)
        else:
            log.WARNING('Found a alignment done progress file in: %s' % alignment_file)

    def touch(self, file):
        with open(file, 'w') as fout:
            fout.write("Done!\n")

    def path(self, *paths):
        return os.path.join(self.opensfm_project_path, *paths)

    def take_own_features(self, job):
        """
        Give this submodel its own copy of the features and the matches of its
        images. The rolling shutter correction writes into both, and the
        submodels of a split on one machine share those of the job.
        :param job OSFMContext of the whole job
        """
        list_path = self.path("image_list.txt")
        try:
            with open(list_path, "r", encoding="utf-8") as f:
                images = tuple(os.path.basename(line.strip()) for line in f if line.strip())
        except (OSError, ValueError) as e:
            raise system.ExitException("Cannot read saved photo list %s: %s" % (list_path, str(e)))
        if not images:
            raise system.ExitException("Cannot read saved photo list %s: list is empty" % list_path)
        for folder in ["features", "matches"]:
            remove(self.path(folder))
            os.mkdir(self.path(folder))
            for name in os.listdir(job.path(folder)):
                if name.startswith(images):
                    shutil.copyfile(job.path(folder, name), self.path(folder, name))

    def discard_reconstruction(self, with_features=False):
        """
        Delete what a stopped reconstruction of this submodel left behind
        :param with_features True if the submodel has features of its own,
            not those of the job
        """
        names = ["tracks.csv", "reconstruction.json", "rs_done.txt"]
        if with_features:
            names += ["features", "matches"]
        for name in names:
            remove(self.path(name))
        remove(self.path("..", "cameras.json"))

    def discard_alignment(self):
        """Give this submodel back the reconstruction it had before the alignment"""
        remove(self.path("reconstruction.aligned.json"))
        unaligned = self.path("reconstruction.unaligned.json")
        if io.file_exists(unaligned):
            os.replace(unaligned, self.recon_file())

    def extract_cameras(self, output, rerun=False):
        if not os.path.exists(output) or rerun:
            try:
                reconstruction_file = self.path("reconstruction.json")
                with open(output, 'w') as fout:
                    fout.write(json.dumps(camera.get_cameras_from_opensfm(reconstruction_file), indent=4))
            except Exception as e:
                log.WARNING("Cannot export cameras to %s. %s." % (output, str(e)))
        else:
            log.INFO("Already extracted cameras")
    
    def convert_and_undistort(self, max_size, rerun=False, imageFilter=None, image_list=None, runId="nominal"):
        log.INFO("Undistorting %s ..." % self.opensfm_project_path)
        done_flag_file = self.path("undistorted", "%s_done.txt" % runId)

        if not io.file_exists(done_flag_file) or rerun:
            # OpenSfM has no default for the width of the views it cuts a
            # panorama into. The data set reads its configuration when it is
            # opened, so the width is written before.
            panorama_view_width = self.panorama_view_width(max_size)
            if panorama_view_width is not None:
                self.update_config({'depthmap_resolution': panorama_view_width})

            ds = self._open_dataset()

            if image_list is not None:
                ds._set_image_list(image_list)

            # The reader opens each of these paths with GDAL, which goes by
            # content. A photo stays only when it is a TIFF file on disk.
            for name, path in list(ds.image_files.items()):
                try:
                    if not os.path.isfile(path):
                        raise get_image_size.NotATiffError("it is not a file")
                    get_image_size.check_tiff(path)
                except get_image_size.NotATiffError as e:
                    log.WARNING("%s will not be used: %s" % (name, str(e)))
                    del ds.image_files[name]
            ds.image_list = [name for name in ds.image_list if name in ds.image_files]

            undistort.run_dataset(ds, "reconstruction.json", 
                                  0, None, "undistorted", imageFilter)
            
            self.touch(done_flag_file)
        else:
            log.WARNING("Already undistorted (%s)" % runId)

    def restore_reconstruction_backup(self):
        if os.path.exists(self.recon_backup_file()):
            # This time export the actual reconstruction.json
            # (containing only the primary band)
            if os.path.exists(self.recon_file()):
                os.remove(self.recon_file())
            os.replace(self.recon_backup_file(), self.recon_file())
            log.INFO("Restored reconstruction.json")

    def backup_reconstruction(self):
        log.INFO("Backing up reconstruction")
        with open(self.recon_file(), 'rb') as f:
            write_atomic(self.recon_backup_file(), f.read())

    def recon_backup_file(self):
        return self.path("reconstruction.backup.json")
    
    def recon_file(self):
        return self.path("reconstruction.json")

    def add_shots_to_reconstruction(self, p2s):
        with open(self.recon_file()) as f:
            reconstruction = json.loads(f.read())

        # Augment reconstruction.json
        for recon in reconstruction:
            shots = recon['shots']
            sids = list(shots)
            
            for shot_id in sids:
                secondary_photos = p2s.get(shot_id)
                if secondary_photos is None:
                    log.WARNING("Cannot find secondary photos for %s" % shot_id)
                    continue

                for p in secondary_photos:
                    shots[p.filename] = shots[shot_id]

        with open(self.recon_file(), 'w') as f:
            f.write(json.dumps(reconstruction))


    def panorama_view_width(self, max_size):
        """
        Width in pixels of the flat views that a panorama is cut into.
        A view covers 90 of the 360 degrees, so a quarter of the panorama
        width keeps its resolution. OpenSfM takes one width for all
        panoramas: the widest one decides.
        :param max_size largest side allowed for an undistorted image
        :return width, or None if no camera of the project is a panorama
        """
        cameras = self._open_dataset().load_camera_models().values()
        widths = [c.width for c in cameras if pygeometry.Camera.is_panorama(c.projection_type)]

        if not widths:
            return None

        return min(max(widths) // 4, max_size)

    def update_config(self, cfg_dict):
        cfg_file = self.get_config_file_path()
        log.INFO("Updating %s" % cfg_file)
        if os.path.exists(cfg_file):
            try:
                with open(cfg_file) as fin:
                    cfg = yaml.safe_load(fin)
                for k, v in cfg_dict.items():
                    cfg[k] = v
                    log.INFO("%s: %s" % (k, v))
                write_atomic(cfg_file, yaml.dump(cfg, default_flow_style=False))
            except Exception as e:
                log.WARNING("Cannot update configuration file %s: %s" % (cfg_file, str(e)))
        else:
            log.WARNING("Tried to update configuration, but %s does not exist." % cfg_file)

    def export_stats(self, rerun=False):
        log.INFO("Export reconstruction stats")
        stats_path = self.path("stats", "stats.json")
        if not os.path.exists(stats_path) or rerun:
            self.run("compute_statistics --diagram_max_points 100000")
        else:
            log.WARNING("Found existing reconstruction stats %s" % stats_path)
        self.clear_errors_of_missing_heights(stats_path)

    def clear_errors_of_missing_heights(self, stats_path):
        """
        Take the height errors of ground control points without a height out of
        the statistics. OpenSfM compares such a point with height 0.
        """
        gcp_path = self.path("ground_control_points.json")
        if not os.path.exists(gcp_path) or not os.path.exists(stats_path):
            return
        with open(gcp_path) as f:
            without_height = {p["id"] for p in json.load(f)["points"] if "altitude" not in p["position"]}
        if not without_height:
            return

        with open(stats_path) as f:
            stats = json.load(f)
        gcp_errors = stats.get("gcp_errors", {})
        measured = [d for d in gcp_errors.get("details", []) if d["error"] is not None]
        wrong = [d for d in measured if d["id"] in without_height and d["error"]["z"] is not None]
        if not wrong:
            return

        for detail in wrong:
            detail["error"]["z"] = None
        gcp_errors.update(gcp_error_stats(measured))
        for key, role in (("gcp_only", "gcp"), ("cp_only", "checkpoint")):
            gcp_errors[key] = gcp_error_stats([d for d in measured if d["role"] == role])
        write_atomic(stats_path, json.dumps(stats))

    def export_report(self, report_path, odm_stats, rerun=False):
        log.INFO("Exporting report to %s" % report_path)

        osfm_report_path = self.path("stats", "report.pdf")
        if not os.path.exists(report_path) or rerun:
            data = self._open_dataset()
            pdf_report = report.Report(data, dict(odm_stats, gcp_errors=missing_heights_as_nan(odm_stats.get("gcp_errors", {}))))
            pdf_report.generate_report()
            pdf_report.save_report("report.pdf")
            
            if os.path.exists(osfm_report_path):
                if os.path.exists(report_path):
                    os.unlink(report_path)
                shutil.move(osfm_report_path, report_path)
            else:
                log.WARNING("Report could not be generated")
        else:
            log.WARNING("Report %s already exported" % report_path)
    
    def write_reference_lla(self, offset_x, offset_y, proj4):
        reference_lla = self.path("reference_lla.json")

        longlat = CRS.from_epsg("4326")
        lon, lat = location.transform2(CRS.from_proj4(proj4), longlat, offset_x, offset_y)

        with open(reference_lla, 'w') as f:
            f.write(json.dumps({
                'latitude': lat,
                'longitude': lon,
                'altitude': 0.0
            }, indent=4))
        
        log.INFO("Wrote reference_lla.json")

    def export_geocoords(self, proj4, offset, photos=()):
        """
        Write reconstruction.geocoords.json, the reconstruction moved from the
        local frame of reference_lla.json to map coordinates minus the offset.

        A map projection scales horizontal distances and leaves heights alone,
        which no camera pose can hold. So each camera gets its exact easting and
        northing, a true rotation, and a height above the ground it sees that
        follows the map scale. The rays then meet the ground at its map position.
        The ground level comes from the sparse points of tracks.csv that the
        camera sees. Each sparse point takes its exact map position.
        :param proj4 (str) map projection
        :param offset ((float, float)) easting and northing to subtract
        :param photos photos of the job when the model was fitted to their
            positions: the log warns when their heights tilt it
        """
        data = self._open_dataset()
        reference = data.load_reference()
        tracks_manager = data.load_tracks_manager()
        project = Transformer.from_crs(CRS.from_epsg(4979), CRS.from_proj4(proj4), always_xy=True).transform

        def to_map(xyz):
            lat, lon, alt = reference.to_lla(*np.transpose(xyz))
            return np.column_stack(project(lon, lat, alt)) - [offset[0], offset[1], 0]

        reconstructions = data.load_reconstruction()
        # Checked here because a large reconstruction takes long to load
        if photos:
            warn_about_false_heights(reconstructions[0], photos)

        for r in reconstructions:
            points = list(r.points.values())
            positions = to_map([p.coordinates for p in points])
            heights = positions[:, 2]
            height_of = dict(zip((p.id for p in points), heights))

            for instance in r.rig_instances.values():
                seen = [height_of[track_id] for shot_id in instance.keys()
                        for track_id in tracks_manager.get_shot_observations(shot_id)
                        if track_id in height_of]
                # A merged partial reconstruction can hold a camera without points
                ground = np.median(seen if seen else heights)
                instance.pose = pose_to_map(instance.pose, ground, to_map)

            for p, position in zip(points, positions):
                p.coordinates = list(position)

        data.save_reconstruction(reconstructions, "reconstruction.geocoords.json")

    def ground_control_points(self, proj4):
        """
        Load ground control point information.
        """
        gcp_stats_file = self.path("stats", "stats.json")

        if not io.file_exists(gcp_stats_file):
            return []
        
        stats = {}
        try:
            with open(gcp_stats_file) as f:
                stats = json.loads(f.read())
        except:
            log.INFO("Cannot parse %s" % gcp_stats_file)

        if not stats:
            return []
        
        ds = self._open_dataset()
        reference = ds.load_reference()
        t = location.transformer(CRS.from_epsg(4979),
                        CRS.from_proj4(proj4))
        
        def to_geo(point):
            lat, lon, alt = reference.to_lla(point[0], point[1], point[2])
            easting, northing, altitude = t.TransformPoint(lon, lat, alt)
            return [easting, northing, altitude]

        result = []
        for gcp in stats.get("gcp_errors", {}).get("details", []):
            if gcp['error'] is None:
                log.WARNING(f"{gcp['id']} was not used (observations: {len(gcp['observations'])})")
                continue

            geocoords = to_geo(gcp['coordinates'])
            result.append({
                'id': gcp['id'],
                'observations': gcp['observations'],
                'coordinates': geocoords,
                'error': [gcp['error']['x'], gcp['error']['y'], gcp['error']['z']]
            })

        return result
    

    def name(self):
        return os.path.basename(os.path.abspath(self.path("..")))

def gcp_error_stats(details):
    """
    The statistics that OpenSfM gives for the errors of ground control points,
    with those of the height only from points that have one, None without any
    :param details points of the OpenSfM statistics, with z None where the height is missing
    """
    if not details:
        return {}
    from opensfm.stats import _gps_gcp_opk_errors_stats as error_stats # It loads matplotlib

    axes = ["x", "y", "z"]
    has_height = [d["error"]["z"] is not None for d in details]
    errors = np.array([[d["error"][axis] or 0.0 for axis in axes] for d in details])
    stats = error_stats(errors, axes)
    of_heights = error_stats(errors[has_height], axes)
    for key in ("mean", "std", "error"):
        stats[key]["z"] = of_heights[key]["z"] if of_heights else None
    stats["le90"] = of_heights["le90"] if of_heights else None
    return stats

def missing_heights_as_nan(gcp_errors):
    """The report writes every error as a number, and a missing one as nan"""
    if isinstance(gcp_errors, dict):
        return {k: float("nan") if v is None and k in ("z", "le90") else missing_heights_as_nan(v)
                for k, v in gcp_errors.items()}
    if isinstance(gcp_errors, list):
        return [missing_heights_as_nan(v) for v in gcp_errors]
    return gcp_errors

def pose_to_map(pose, ground, to_map):
    """
    Move a camera pose to map coordinates.
    :param pose (pygeometry.Pose) pose in the local frame
    :param ground (float) map height of the ground that the camera sees
    :param to_map (function) converts an array of local positions, one per row, to map coordinates
    :return (pygeometry.Pose) pose in map coordinates
    """
    origin = pose.get_origin()
    x, y, z = to_map([origin])[0]

    # Local derivative of the projection, at ground level below the camera
    below = origin - [0, 0, z - ground]
    steps = to_map(below + np.vstack([np.zeros(3), np.eye(3)]))
    jacobian = (steps[1:] - steps[0]).T

    # Its rotation, without the map scale
    u, _, vt = np.linalg.svd(jacobian)
    rotation = np.dot(u, vt)

    east, north, up = np.linalg.norm(jacobian, axis=1)
    scale = np.sqrt(east * north) / up

    # Rotation first: the translation of a pose is computed with its rotation
    result = pygeometry.Pose()
    result.set_rotation_matrix(np.dot(pose.get_rotation_matrix(), rotation.T))
    result.set_origin(np.array([x, y, ground + scale * (z - ground)]))
    return result

def get_submodel_argv(args, submodels_path = None, submodel_name = None):
    """
    Gets argv for a submodel starting from the args passed to the application startup.
    Additionally, if project_name, submodels_path and submodel_name are passed, the function
    handles the <project name> value and --project-path detection / override.
    When all arguments are set to None, --project-path and project name are always removed.

    :return the same as argv, but removing references to --split, 
        setting/replacing --project-path and name
        removing --rerun-from, --rerun, --rerun-all, --sm-cluster
        removing --pc-las, --pc-csv, --pc-ept, --tiles flags (processing these is wasteful)
        adding --orthophoto-cutline
        adding --dem-euclidean-map
        adding --skip-3dmodel (split-merge does not support 3D model merging)
        tweaking --crop if necessary (DEM merging makes assumption about the area of DEMs and their euclidean maps that require cropping. If cropping is skipped, this leads to errors.)
        removing --gcp (the GCP path if specified is always "gcp_list.txt")
        reading the contents of --cameras
        reading the contents of --boundary
    """
    assure_always = ['orthophoto_cutline', 'dem_euclidean_map', 'skip_3dmodel', 'skip_report']
    remove_always = ['split', 'split_overlap', 'split_image_groups', 'rerun_from', 'rerun', 'gcp', 'end_with', 'sm_cluster', 'rerun_all', 'pc_csv', 'pc_las', 'pc_ept', 'tiles', 'copy_to', 'cog']
    read_json_always = ['cameras', 'boundary']

    argv = sys.argv

    # Startup script (/path/to/run.py)
    startup_script = argv[0]

    # On Windows, make sure we always invoke the "run.bat" file
    if sys.platform == 'win32':
        startup_script_dir = os.path.dirname(startup_script)
        startup_script = os.path.join(startup_script_dir, "run")

    result = [startup_script] 

    args_dict = vars(args).copy()
    set_keys = [k[:-len("_is_set")] for k in args_dict.keys() if k.endswith("_is_set")]

    # Handle project name and project path (special case)
    if "name" in set_keys:
        del args_dict["name"]
        set_keys.remove("name")

    if "project_path" in set_keys:
        del args_dict["project_path"]
        set_keys.remove("project_path")

    # Remove parameters
    set_keys = [k for k in set_keys if k not in remove_always]

    # Assure parameters
    for k in assure_always:
        if not k in set_keys:
            set_keys.append(k)
            args_dict[k] = True
    
    # Read JSON always
    for k in read_json_always:
        if k in set_keys:
            try:
                if isinstance(args_dict[k], str):
                    args_dict[k] = io.path_or_json_string_to_dict(args_dict[k])
                if isinstance(args_dict[k], dict):
                    args_dict[k] = json.dumps(args_dict[k])
            except ValueError as e:
                log.WARNING("Cannot parse/read JSON: {}".format(str(e)))

    # Handle crop (cannot be zero for split/merge)
    if "crop" in set_keys:
        crop_value = float(args_dict["crop"])
        if crop_value == 0:
            crop_value = 0.015625
        args_dict["crop"] = crop_value

    # Populate result
    for k in set_keys:
        result.append("--%s" % k.replace("_", "-"))
        
        # No second value for booleans
        if isinstance(args_dict[k], bool) and args_dict[k] == True:
            continue
        
        result.append(str(args_dict[k]))
    
    if submodels_path:
        result.append("--project-path")
        result.append(submodels_path)

    if submodel_name:
        result.append(submodel_name)

    return result

def get_submodel_args_dict(args):
    submodel_argv = get_submodel_argv(args)
    result = {}

    i = 0
    while i < len(submodel_argv):
        arg = submodel_argv[i]
        next_arg = None if i == len(submodel_argv) - 1 else submodel_argv[i + 1]

        if next_arg and arg.startswith("--"):
            if next_arg.startswith("--"):
                result[arg[2:]] = True
            else:
                result[arg[2:]] = next_arg
                i += 1
        elif arg.startswith("--"):
            result[arg[2:]] = True
        i += 1

    return result


def get_submodel_paths(submodels_path, *paths):
    """
    :return Existing paths for all submodels
    """
    result = []
    if not os.path.exists(submodels_path):
        return result

    for f in os.listdir(submodels_path):
        if f.startswith('submodel'):
            p = os.path.join(submodels_path, f, *paths) 
            if os.path.exists(p):
                result.append(p)
            else:
                log.WARNING("Missing %s from submodel %s" % (p, f))

    return result

def get_all_submodel_paths(submodels_path, *all_paths):
    """
    :return Existing, multiple paths for all submodels as a nested list (all or nothing for each submodel)
        if a single file is missing from the submodule, no files are returned for that submodel.

        (i.e. get_multi_submodel_paths("path/", "odm_orthophoto.tif", "dem.tif")) -->
                [["path/submodel_0000/odm_orthophoto.tif", "path/submodel_0000/dem.tif"],
                 ["path/submodel_0001/odm_orthophoto.tif", "path/submodel_0001/dem.tif"]]
    """
    result = []
    if not os.path.exists(submodels_path):
        return result

    for f in os.listdir(submodels_path):
        if f.startswith('submodel'):
            all_found = True

            for ap in all_paths:
                p = os.path.join(submodels_path, f, ap) 
                if not os.path.exists(p):
                    log.WARNING("Missing %s from submodel %s" % (p, f))
                    all_found = False

            if all_found:
                result.append([os.path.join(submodels_path, f, ap) for ap in all_paths])

    return result

def is_submodel(opensfm_root):
    # A bit hackish, but works without introducing additional markers / flags
    # Look at the path of the opensfm directory and see if "submodel_" is part of it
    parts = os.path.abspath(opensfm_root).split(os.path.sep)

    return (len(parts) >= 2 and parts[-2][:9] == "submodel_") or \
           os.path.isfile(os.path.join(opensfm_root, "split_merge_stop_at_reconstruction.txt")) or \
           os.path.isfile(os.path.join(opensfm_root, "features", "empty"))