import os

from modules import log
from modules import io
from modules import system
from modules import context
from modules import point_cloud
from modules import types
from modules import gsd
from modules.boundary import (
    boundary_offset,
    compute_boundary_from_shots,
    extent_contained_in_geometry,
    extent_distance_from_geometry,
    load_boundary,
    shots_convex_hull,
)

OUTLIER_DISTANCE_HEIGHT_FACTOR = 10.0
OUTLIER_DISTANCE_MIN_METERS = 200.0

class ODMFilterPoints(types.ODM_Stage):
    def process(self, args, outputs):
        tree = outputs['tree']
        reconstruction = outputs['reconstruction']

        if not os.path.exists(tree.odm_filterpoints): system.mkdir_p(tree.odm_filterpoints)

        inputPointCloud = ""
        
        # check if reconstruction was done before
        if not io.file_exists(tree.filtered_point_cloud) or self.rerun():
            if args.fast_orthophoto:
                inputPointCloud = os.path.join(tree.opensfm, 'reconstruction.ply')
            else:
                inputPointCloud = tree.openmvs_model

            # Check if we need to compute boundary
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
                    
            limit_boundary = None
            limit_distance = None
            limit_hull = None
            limit_outside_extent = None

            filter_boundary = boundary_offset(outputs.get('boundary'), reconstruction.get_proj_offset())
            if filter_boundary is None and reconstruction.is_georeferenced() and os.path.exists(inputPointCloud):
                flight_height = gsd.opensfm_reconstruction_flight_height(tree.opensfm_reconstruction)
                if flight_height is not None:
                    hull = shots_convex_hull(tree.opensfm_reconstruction)
                    if hull is not None:
                        limit_distance = max(OUTLIER_DISTANCE_MIN_METERS, OUTLIER_DISTANCE_HEIGHT_FACTOR * flight_height)
                        limit_geom = hull.Buffer(limit_distance)
                        input_extent = point_cloud.get_extent(inputPointCloud)
                        if not extent_contained_in_geometry(input_extent, limit_geom):
                            outside_extent = point_cloud.get_outside_extent(inputPointCloud, limit_geom.ExportToWkt())
                            if outside_extent is not None:
                                limit_boundary = load_boundary(limit_geom.ExportToJson())
                                limit_hull = hull
                                limit_outside_extent = outside_extent
                                filter_boundary = limit_boundary

            point_cloud.filter(inputPointCloud, tree.filtered_point_cloud, tree.filtered_point_cloud_stats,
                                standard_deviation=args.pc_filter, 
                                sample_radius=args.pc_sample,
                                boundary=filter_boundary,
                                max_concurrency=args.max_concurrency)
            
            # Quick check
            info = point_cloud.ply_info(tree.filtered_point_cloud)
            if info["vertex_count"] == 0:
                extra_msg = ''
                if 'boundary' in outputs:
                    extra_msg = '. Also, since you used a boundary setting, make sure that the boundary polygon you specified covers the reconstruction area correctly.'
                elif limit_boundary is not None:
                    extra_msg = '. Also, no points remained within %.0f m of the camera area. Check the camera positions or set --boundary by hand.' % limit_distance
                raise system.ExitException("Uh oh! We ended up with an empty point cloud. This means that the reconstruction did not succeed. Have you followed best practices for data acquisition? See https://docs.webodm.org/flying-tips/%s" % extra_msg)

            if limit_outside_extent is not None:
                output_extent = point_cloud.get_extent(tree.filtered_point_cloud)
                reach_before = extent_distance_from_geometry(limit_outside_extent, limit_hull)
                reach_after = extent_distance_from_geometry(output_extent, limit_hull)
                log.WARNING(
                    "Dropped points more than %.0f m from the camera area "
                    "(cloud reached %.0f m away, now %.0f m). "
                    "Use --boundary to set the area by hand."
                    % (limit_distance, reach_before, reach_after)
                )
        else:
            log.WARNING('Found a valid point cloud file in: %s' %
                            tree.filtered_point_cloud)
        
        if args.optimize_disk_space and inputPointCloud:
            if os.path.isfile(inputPointCloud):
                os.remove(inputPointCloud)
