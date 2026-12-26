import math
import os

from modules import log
from modules import io
from modules import system
from modules import context
from modules import point_cloud
from modules import types
from modules import gsd
from modules.boundary import boundary_offset, compute_boundary_from_shots

OUTLIER_DISTANCE_HEIGHT_FACTOR = 10.0
OUTLIER_DISTANCE_MIN_METERS = 200.0
OUTLIER_DEPTH_HEIGHT_FACTOR = 0.25
OUTLIER_DEPTH_MIN_METERS = 20.0

class ODMFilterPoints(types.ODM_Stage):
    writes = ["odm_filterpoints"]

    @property
    def needs(self):
        if self.args.fast_orthophoto:
            return {"opensfm/reconstruction.ply": "opensfm"}
        return {"opensfm/undistorted/openmvs/scene_dense_dense_filtered.ply": "openmvs"}

    def process(self, args, outputs):
        tree = outputs['tree']
        reconstruction = outputs['reconstruction']

        if not os.path.exists(tree.odm_filterpoints): system.mkdir_p(tree.odm_filterpoints)

        # The georeferencing stage takes its cropping area from this boundary,
        # also when it runs again and this stage does not
        self.compute_boundary(args, outputs)

        # check if reconstruction was done before
        if not io.file_exists(tree.filtered_point_cloud) or self.rerun():
            inputPointCloud = self.input_point_cloud(args, tree)

            filter_boundary = boundary_offset(outputs.get('boundary'), reconstruction.get_proj_offset())
            limit_distance = None
            flight_height = None
            if filter_boundary is None and reconstruction.is_georeferenced():
                flight_height = gsd.opensfm_reconstruction_flight_height(tree.opensfm_reconstruction)
                if flight_height is not None:
                    limit_distance = max(OUTLIER_DISTANCE_MIN_METERS, OUTLIER_DISTANCE_HEIGHT_FACTOR * flight_height)
                    filter_boundary = compute_boundary_from_shots(tree.opensfm_reconstruction, limit_distance)
                    if filter_boundary is not None:
                        log.INFO(
                            "Leaving out points more than %.0f m from the camera area. "
                            "Use --boundary to set the area by hand." % limit_distance
                        )
                    else:
                        limit_distance = None

            point_cloud.filter(inputPointCloud, tree.filtered_point_cloud, tree.filtered_point_cloud_stats,
                                standard_deviation=args.pc_filter, 
                                sample_radius=args.pc_sample,
                                boundary=filter_boundary,
                                max_concurrency=args.max_concurrency,
                                min_height=self.height_limit(reconstruction, tree.opensfm_reconstruction, flight_height))
            
            # Quick check
            info = point_cloud.ply_info(tree.filtered_point_cloud)
            if info["vertex_count"] == 0:
                extra_msg = ''
                if 'boundary' in outputs:
                    extra_msg = '. Also, since you used a boundary setting, make sure that the boundary polygon you specified covers the reconstruction area correctly.'
                elif limit_distance is not None:
                    extra_msg = '. Also, no points remained within %.0f m of the camera area. Check the camera positions or set --boundary by hand.' % limit_distance
                raise system.ExitException("Uh oh! We ended up with an empty point cloud. This means that the reconstruction did not succeed. Have you followed best practices for data acquisition? See https://docs.webodm.org/flying-tips/%s" % extra_msg)
        else:
            log.WARNING('Found a valid point cloud file in: %s' %
                            tree.filtered_point_cloud)

    def height_limit(self, reconstruction, reconstruction_json, flight_height=None):
        """
        Height below which a point is a stray one, or None when there is no limit.
        A job runs without the limit when it cannot be worked out.
        :param flight_height the flight height, when the caller has it already
        """
        try:
            # Without georeferencing the scale of the model is unknown
            if not reconstruction.is_georeferenced() or not reconstruction.georef.is_in_meters():
                return None
            if flight_height is None:
                flight_height = gsd.opensfm_reconstruction_flight_height(reconstruction_json)
            if flight_height is None:
                return None

            # A few sparse points can lie deep below the ground, so the lowest one is no measure of it
            ground_height = gsd.opensfm_reconstruction_height_percentile(reconstruction_json, 1)
            limit = ground_height - max(OUTLIER_DEPTH_MIN_METERS, OUTLIER_DEPTH_HEIGHT_FACTOR * flight_height)
            return limit if math.isfinite(limit) else None
        except Exception as e:
            log.WARNING("Cannot work out the height limit, going on without it: %s" % str(e))
            return None

    def pass_over(self, args, outputs):
        self.compute_boundary(args, outputs)

    def compute_boundary(self, args, outputs):
        """Set outputs['boundary'] from the camera shots, for --auto-boundary"""
        tree = outputs['tree']
        reconstruction = outputs['reconstruction']

        if args.auto_boundary:
            if reconstruction.is_georeferenced():
                if not 'boundary' in outputs:
                    boundary_distance = None

                    if args.auto_boundary_distance > 0:
                        boundary_distance = args.auto_boundary_distance
                    else:
                        avg_gsd = gsd.opensfm_reconstruction_average_gsd(tree.opensfm_reconstruction)
                        if avg_gsd is not None:
                            boundary_distance = avg_gsd * 100 # 100 is arbitrary

                    if boundary_distance is not None:
                        outputs['boundary'] = compute_boundary_from_shots(tree.opensfm_reconstruction, boundary_distance, reconstruction.get_proj_offset())
                        if outputs['boundary'] is None:
                            log.WARNING("Cannot compute boundary from camera shots")
                    else:
                        log.WARNING("Cannot compute boundary (GSD cannot be estimated)")
                else:
                    log.WARNING("--auto-boundary set but so is --boundary, will use --boundary")
            else:
                log.WARNING("Not a georeferenced reconstruction, will ignore --auto-boundary")

    def input_point_cloud(self, args, tree):
        if args.fast_orthophoto:
            return os.path.join(tree.opensfm, 'reconstruction.ply')
        else:
            return tree.openmvs_model

    def free_disk_space(self, args, outputs):
        inputPointCloud = self.input_point_cloud(args, outputs['tree'])
        if os.path.isfile(inputPointCloud):
            os.remove(inputPointCloud)
