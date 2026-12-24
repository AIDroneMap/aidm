import fiona
import fiona.crs
import os
import io
import json
import numpy as np
from pyproj import CRS
from modules.location import transformer
from osgeo import ogr
from modules.shots import get_origin

def shots_convex_hull(reconstruction_json, reconstruction_offset=(0, 0)):
    """Return the 2D convex hull geometry of camera positions with GPS, or None if fewer than three exist."""
    if not os.path.isfile(reconstruction_json):
        raise IOError(reconstruction_json + " does not exist.")

    with open(reconstruction_json) as f:
        data = json.load(f)
    reconstruction = data[0]

    mp = ogr.Geometry(ogr.wkbMultiPoint)

    for shot_image in reconstruction['shots']:
        shot = reconstruction['shots'][shot_image]
        if shot.get('gps_accuracy', [999999])[0] < 999999:
            camera = reconstruction['cameras'][shot['camera']]

            p = ogr.Geometry(ogr.wkbPoint)
            origin = get_origin(shot)

            p.AddPoint_2D(origin[0] + reconstruction_offset[0], origin[1] + reconstruction_offset[1])
            mp.AddGeometry(p)

    if mp.GetGeometryCount() < 3:
        return None

    return mp.ConvexHull()

def compute_boundary_from_shots(reconstruction_json, buffer=0, reconstruction_offset=(0, 0)):
    convexhull = shots_convex_hull(reconstruction_json, reconstruction_offset)
    if convexhull is None:
        return None

    boundary = convexhull.Buffer(buffer)

    return load_boundary(boundary.ExportToJson())

def extent_contained_in_geometry(extent, geom):
    """Return True when all four corners of extent intersect the convex geometry geom."""
    for x in (extent['minx'], extent['maxx']):
        for y in (extent['miny'], extent['maxy']):
            p = ogr.Geometry(ogr.wkbPoint)
            p.AddPoint_2D(x, y)
            if not geom.Intersects(p):
                return False
    return True

def _polygon_ring_coords(geom):
    ring = geom.GetGeometryRef(0)
    coords = np.asarray([(p[0], p[1]) for p in ring.GetPoints()], dtype=np.float64)
    if len(coords) > 1 and np.array_equal(coords[0], coords[-1]):
        coords = coords[:-1]
    return coords

def _convex_polygon_outside_mask(points, coords):
    all_non_neg = np.ones(len(points), dtype=bool)
    all_non_pos = np.ones(len(points), dtype=bool)
    edge_count = len(coords)
    for i in range(edge_count):
        a = coords[i]
        b = coords[(i + 1) % edge_count]
        ab = b - a
        cross = ab[0] * (points[:, 1] - a[1]) - ab[1] * (points[:, 0] - a[0])
        all_non_neg &= cross >= 0.0
        all_non_pos &= cross <= 0.0
    return ~(all_non_neg | all_non_pos)

def points_outside_convex_polygon(points, geom):
    """Return the subset of (N, 2) points outside the convex polygon geom."""
    if len(points) == 0:
        return points
    coords = _polygon_ring_coords(geom)
    if len(coords) < 3:
        return points
    return points[_convex_polygon_outside_mask(points, coords)]

def max_point_distance_from_geometry(points, geom):
    """Return the largest XY distance from an (N, 2) float array of points to convex geometry geom."""
    if len(points) == 0:
        return 0.0

    geom_type = ogr.GT_Flatten(geom.GetGeometryType())
    if geom_type == ogr.wkbPoint:
        vx, vy = geom.GetX(), geom.GetY()
        dx = points[:, 0] - vx
        dy = points[:, 1] - vy
        return float(np.sqrt(np.max(dx * dx + dy * dy)))

    if geom_type == ogr.wkbLineString:
        coords = np.asarray([(p[0], p[1]) for p in geom.GetPoints()], dtype=np.float64)
        closed = False
    elif geom_type == ogr.wkbPolygon:
        coords = _polygon_ring_coords(geom)
        closed = True
    else:
        raise ValueError("Unsupported geometry type: %s" % geom.GetGeometryName())

    if len(coords) == 0:
        return 0.0
    if len(coords) == 1:
        dx = points[:, 0] - coords[0, 0]
        dy = points[:, 1] - coords[0, 1]
        return float(np.sqrt(np.max(dx * dx + dy * dy)))

    edge_count = len(coords) if closed else len(coords) - 1
    edges = [(coords[i], coords[(i + 1) % len(coords)]) for i in range(edge_count)]

    if closed and len(coords) >= 3:
        outside = points[_convex_polygon_outside_mask(points, coords)]
        if len(outside) == 0:
            return 0.0
    else:
        outside = points

    min_dist_sq = np.full(len(outside), np.inf, dtype=np.float64)
    for a, b in edges:
        ab = b - a
        ab_sq = float(np.dot(ab, ab))
        if ab_sq == 0.0:
            diff = outside - a
        else:
            t = np.clip((outside - a) @ ab / ab_sq, 0.0, 1.0)
            diff = outside - (a + t[:, None] * ab)
        dist_sq = diff[:, 0] * diff[:, 0] + diff[:, 1] * diff[:, 1]
        np.minimum(min_dist_sq, dist_sq, out=min_dist_sq)

    return float(np.sqrt(np.max(min_dist_sq)))

def load_boundary(boundary_json, reproject_to_proj4=None):
    if not isinstance(boundary_json, str):
        boundary_json = json.dumps(boundary_json)

    with fiona.open(io.BytesIO(boundary_json.encode('utf-8')), 'r') as src:
        if len(src) != 1:
            raise IOError("Boundary must have a single polygon (found: %s)" % len(src))
        
        geom = src[0]['geometry']

        if geom['type'] != 'Polygon':
            raise IOError("Boundary must have a polygon feature (found: %s)" % geom['type'])

        rings = geom['coordinates']

        if len(rings) == 0:
            raise IOError("Boundary geometry has no rings")
        
        coords = rings[0]
        if len(coords) == 0:
            raise IOError("Boundary geometry has no coordinates")

        dimensions = len(coords[0])

        if reproject_to_proj4 is not None:
            t = transformer(CRS.from_wkt(src.crs_wkt),
                            CRS.from_proj4(reproject_to_proj4))
            coords = [t.TransformPoint(*c)[:dimensions] for c in coords]
        
        return coords

def boundary_offset(boundary, reconstruction_offset):
    if boundary is None or reconstruction_offset is None:
        return boundary
    
    res = []
    dims = len(boundary[0])
    for c in boundary:
        if dims == 2:
            res.append((c[0] - reconstruction_offset[0], c[1] - reconstruction_offset[1]))
        else:
            res.append((c[0] - reconstruction_offset[0], c[1] - reconstruction_offset[1], c[2]))
    
    return res

def as_polygon(boundary):
    if boundary is None:
        return None

    return "POLYGON((" + ", ".join([" ".join(map(str, c)) for c in boundary]) + "))"

def as_geojson(boundary):
    return '{"type":"FeatureCollection","features":[{"type":"Feature","properties":{},"geometry":{"type":"Polygon","coordinates":[%s]}}]}' % str(list(map(list, boundary)))

def export_to_bounds_files(boundary, proj4, bounds_json_file, bounds_gpkg_file):
    with open(bounds_json_file, "w") as f:
        f.write(json.dumps({
            "type": "FeatureCollection",
            "name": "bounds",
            "features": [{
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [boundary]
                }
            }]
        }))
    
    if os.path.isfile(bounds_gpkg_file):
        os.remove(bounds_gpkg_file)

    with fiona.open(bounds_json_file, 'r') as src:
        with fiona.open(bounds_gpkg_file, 'w', driver='GPKG',
                        crs=fiona.crs.from_string(proj4),
                        schema=src.schema) as dst:
            for feature in src:
                dst.write(feature)

