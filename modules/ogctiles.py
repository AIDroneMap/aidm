import os
import sys
import shutil
import json
import math
from modules.utils import double_quote
from modules import io
from modules import log
from modules import system
from modules.entwine import build_entwine
from modules.journal import write_atomic
import fiona
import numpy as np
from pyproj import Proj
from shapely.geometry import shape

# Degrees. Rounding alone gives an angle on the central meridian, and this one moves nothing visible.
MIN_CONVERGENCE = 1e-6

def turn_to_true_north(tileset_path, proj4, lat, lon):
    """
    Turn a model that Obj2Tiles placed on the globe from map north to true north.

    Obj2Tiles takes the axes of the model for true east and true north, but they
    are the axes of the map projection. The angle between the two is the
    convergence of the meridians. The transform of the root tile is turned by it
    around the vertical at the reference point. All tiles below the root are in
    its local frame and stay as they are.
    :param tileset_path (str) tileset.json of the model
    :param proj4 (str) map projection of the model
    :param lat, lon (float) reference point that Obj2Tiles got, in degrees
    """
    convergence = Proj(proj4).get_factors(lon, lat, errcheck=True).meridian_convergence
    if abs(convergence) < MIN_CONVERGENCE:
        return

    with open(tileset_path, encoding="utf-8") as f:
        tileset = json.load(f)

    # The 16 numbers go column by column, so each row here is one column of the
    # matrix: the three axes of the model and its origin, all in ECEF
    columns = np.array(tileset["root"]["transform"], dtype=float).reshape(4, 4)

    # The vertical is taken from the position and not from an axis of the model,
    # because Obj2Tiles stores the axes for a glTF viewer, where Z is not up
    phi, lam, angle = math.radians(lat), math.radians(lon), math.radians(-convergence)
    x, y, z = math.cos(phi) * math.cos(lam), math.cos(phi) * math.sin(lam), math.sin(phi)
    cross = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    rotation = np.eye(3) + math.sin(angle) * cross + (1 - math.cos(angle)) * cross @ cross
    columns[:3, :3] = columns[:3, :3] @ rotation.T

    tileset["root"]["transform"] = columns.flatten().tolist()
    write_atomic(tileset_path, json.dumps(tileset, separators=(",", ":"), allow_nan=False))
    log.INFO("Turned the 3D tiles model by %.3f degrees, from map north to true north" % -convergence)

def build_textured_model(input_obj, output_path, reference_lla = None, model_bounds_file=None, rerun=False, proj4=None):
    if not os.path.isfile(input_obj):
        log.WARNING("No input OBJ file to process")
        return

    if rerun and io.dir_exists(output_path):
        log.WARNING("Removing previous 3D tiles directory: %s" % output_path)
        try:
            shutil.rmtree(output_path)
        except OSError as e:
            log.WARNING("Cannot remove previous 3D tiles directory %s: %s" % (output_path, str(e)))
            return

    log.INFO("Generating OGC 3D Tiles textured model")
    lat = lon = alt = 0
    
    # Read reference_lla.json (if provided)
    if reference_lla is not None and os.path.isfile(reference_lla):
        try:
            with open(reference_lla) as f:
                reference_lla = json.loads(f.read())
                lat = float(reference_lla['latitude'])
                lon = float(reference_lla['longitude'])
                alt = float(reference_lla['altitude'])
        except Exception as e:
            log.WARNING("Cannot read %s: %s" % (reference_lla, str(e)))

    # Read model bounds (if provided)
    divisions = 1 # default
    DIV_THRESHOLD = 10000 # m^2 (this is somewhat arbitrary)

    if model_bounds_file is not None and os.path.isfile(model_bounds_file):
        try:
            with fiona.open(model_bounds_file, 'r') as f:
                if len(f) == 1:
                    poly = shape(f[1]['geometry'])
                    area = poly.area
                    log.INFO("Approximate area: %s m^2" % round(area, 2))

                    if area < DIV_THRESHOLD:
                        divisions = 0
                    else:
                        divisions = math.ceil(math.log((area / DIV_THRESHOLD), 4))
                else:
                    log.WARNING("Invalid boundary file: %s" % model_bounds_file)
        except Exception as e:
            log.WARNING("Cannot read %s: %s" % (model_bounds_file, str(e)))

    tileset_path = os.path.join(output_path, "tileset.json")
    built = False
    try:
        kwargs = {
            'input': input_obj,
            'output': output_path,
            'divisions': divisions,
            'lat': lat,
            'lon': lon,
            'alt': alt,
        }
        system.run('Obj2Tiles "{input}" "{output}" -t --divisions {divisions} --lat {lat} --lon {lon} --alt {alt} '.format(**kwargs))
        built = True

    except Exception as e:
        log.WARNING("Cannot build 3D tiles textured model: %s" % str(e))

    if not os.path.isfile(tileset_path):
        if built:
            log.WARNING(
                "3D tiles model is incomplete: Obj2Tiles reported no failure, but %s is missing."
                % tileset_path
            )
        if io.dir_exists(output_path):
            log.WARNING("Removing incomplete 3D tiles model directory %s so the next start tries again." % output_path)
            try:
                shutil.rmtree(output_path)
            except OSError as e:
                log.WARNING("Cannot remove incomplete 3D tiles model directory %s: %s" % (output_path, str(e)))
    elif proj4 is not None:
        try:
            turn_to_true_north(tileset_path, proj4, lat, lon)
        except Exception as e:
            log.WARNING("Cannot turn the 3D tiles model from map north to true north, it stays as Obj2Tiles wrote it: %s" % str(e))

def build_pointcloud(input_pointcloud, output_path, max_concurrency, rerun=False):
    if not os.path.isfile(input_pointcloud):
        log.WARNING("No input point cloud file to process")
        return

    if rerun and io.dir_exists(output_path):
        log.WARNING("Removing previous 3D tiles directory: %s" % output_path)
        shutil.rmtree(output_path)

    log.INFO("Generating OGC 3D Tiles point cloud")
    
    try:
        if not os.path.isdir(output_path):
            os.mkdir(output_path)

        tmpdir = os.path.join(output_path, "tmp")
        entwine_output = os.path.join(output_path, "entwine")
        
        build_entwine([input_pointcloud], tmpdir, entwine_output, max_concurrency, "EPSG:4978")
        
        kwargs = {
            'input': entwine_output,
            'output': output_path,
        }
        system.run('entwine convert -i "{input}" -o "{output}"'.format(**kwargs))

        for d in [tmpdir, entwine_output]:
            if os.path.isdir(d):
                shutil.rmtree(d)
    except Exception as e:
        log.WARNING("Cannot build 3D tiles point cloud: %s" % str(e))


def build_3dtiles(args, tree, reconstruction, rerun=False, split=False):
    """
    Make the tiles of the textured model and of the point cloud
    :param split True for a split job, which has no model of the whole area
    """
    tiles_output_path = tree.ogc_tiles
    model_output_path = os.path.join(tiles_output_path, "model")
    pointcloud_output_path = os.path.join(tiles_output_path, "pointcloud")

    if rerun and os.path.exists(tiles_output_path):
        shutil.rmtree(tiles_output_path)
    
    if not os.path.isdir(tiles_output_path):
        os.mkdir(tiles_output_path)

    # Model 

    model_tileset_path = os.path.join(model_output_path, "tileset.json")
    if split:
        log.WARNING("--3d-tiles makes no tiles of the 3D model in a split job, only those of the point cloud. "
                    "The 3D models of the submodels are not joined. For a tiled 3D model, process the images without a split")
    elif not os.path.isfile(model_tileset_path) or rerun:
        reference_lla = os.path.join(tree.opensfm, "reference_lla.json")
        model_bounds_file = os.path.join(tree.odm_georeferencing, 'odm_georeferenced_model.bounds.gpkg')

        input_obj = os.path.join(tree.odm_texturing, tree.odm_textured_model_obj)
        if not os.path.isfile(input_obj):
            input_obj = os.path.join(tree.odm_25dtexturing, tree.odm_textured_model_obj)

        build_textured_model(input_obj, model_output_path, reference_lla, model_bounds_file, rerun or os.path.isdir(model_output_path),
                             proj4=reconstruction.get_proj_srs())
    else:
        log.WARNING("OGC 3D Tiles model %s already generated" % model_output_path)

    # Point cloud
    
    if not os.path.isdir(pointcloud_output_path) or rerun:
        build_pointcloud(tree.odm_georeferencing_model_laz, pointcloud_output_path, args.max_concurrency, rerun)
    else:
        log.WARNING("OGC 3D Tiles point cloud %s already generated" % pointcloud_output_path)