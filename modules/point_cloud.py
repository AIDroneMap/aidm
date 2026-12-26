import os, sys, shutil, tempfile, math, json
import numpy as np
from scipy.spatial import cKDTree
from modules import system
from modules import log
from modules import context
from modules.system import run
from modules import entwine
from modules import io
from modules.concurrency import parallel_map
from modules.utils import double_quote
from modules.boundary import as_polygon, as_geojson
from modules.dem.pdal import run_pipeline
from modules.opc import classify
from modules.dem import commands

def ply_info(input_ply):
    if not os.path.exists(input_ply):
        raise IOError("%s does not exist" % input_ply)

    # Read PLY header, check if point cloud has normals
    has_normals = False
    has_views = False
    vertex_count = 0

    with open(input_ply, 'r', errors='ignore') as f:
        line = f.readline().strip().lower()
        i = 0
        while line != "end_header":
            line = f.readline().strip().lower()
            props = line.split(" ")
            if len(props) == 3:
                if props[0] == "property" and props[2] in ["nx", "normalx", "normal_x"]:
                    has_normals = True
                if props[0] == "property" and props[2] in ["views"]:
                    has_views = True
                elif props[0] == "element" and props[1] == "vertex":
                    vertex_count = int(props[2])
            i += 1
            if i > 100:
                raise IOError("Cannot find end_header field. Invalid PLY?")
            

    return {
        'has_normals': has_normals,
        'vertex_count': vertex_count,
        'has_views': has_views,
        'header_lines': i + 1
    }


def split(input_point_cloud, outdir, filename_template, capacity, dims=None):
    log.INFO("Splitting point cloud filtering in chunks of {} vertices".format(capacity))

    if not os.path.exists(input_point_cloud):
        log.ERROR("{} does not exist, cannot split point cloud. The program will now exit.".format(input_point_cloud))
        sys.exit(1)

    if not os.path.exists(outdir):
        system.mkdir_p(outdir)

    if len(os.listdir(outdir)) != 0:
        log.ERROR("%s already contains some files. The program will now exit.".format(outdir))
        sys.exit(1)

    cmd = 'pdal split -i "%s" -o "%s" --capacity %s ' % (input_point_cloud, os.path.join(outdir, filename_template), capacity)
    
    if filename_template.endswith(".ply"):
        cmd += ("--writers.ply.sized_types=false "
                "--writers.ply.storage_mode=\"little endian\" ")
    if dims is not None:
        cmd += '--writers.ply.dims="%s"' % dims
    system.run(cmd)

    return [os.path.join(outdir, f) for f in os.listdir(outdir)]


def filter(input_point_cloud, output_point_cloud, output_stats, standard_deviation=2.5, sample_radius=0, boundary=None, max_concurrency=1, min_height=None):
    """
    Filters a point cloud
    :param min_height leave out the points below this height, in the units of the point cloud
    """
    if not os.path.exists(input_point_cloud):
        log.ERROR("{} does not exist. The program will now exit.".format(input_point_cloud))
        sys.exit(1)

    args = [
        '--input "%s"' % input_point_cloud,
        '--output "%s"' % output_point_cloud,
        '--concurrency %s' % max_concurrency
    ]

    if sample_radius > 0:
        log.INFO("Sampling points around a %sm radius" % sample_radius)
        args.append('--radius %s' % sample_radius)

    meank = 16
    log.INFO("Filtering {} (statistical, meanK {}, standard deviation {})".format(input_point_cloud, meank, standard_deviation))
    args.append('--meank %s' % meank)
    args.append('--std %s' % standard_deviation)
    args.append('--stats "%s"' % output_stats)
    
    boundary_json_file = None
    if boundary is not None:
        fd, boundary_json_file = tempfile.mkstemp(suffix='.boundary.json')
        os.close(fd)
        with open(boundary_json_file, 'w') as f:
            f.write(as_geojson(boundary))
        args.append('--boundary "%s"' % boundary_json_file)

    try:
        system.run('"%s" %s' % (context.fpcfilter_path, " ".join(args)))
    finally:
        if boundary_json_file and os.path.exists(boundary_json_file):
            os.remove(boundary_json_file)

    if not os.path.exists(output_point_cloud):
        log.WARNING("{} not found, filtering has failed.".format(output_point_cloud))
    elif min_height is not None:
        try:
            cut_below(output_point_cloud, output_stats, min_height)
        except Exception as e:
            log.WARNING("Cannot apply the height limit, going on without it: %s" % str(e))


# Points read at a time from a filtered point cloud
PLY_BLOCK_SIZE = 1000000

def read_filtered_ply(path):
    """
    Read the points of a file that FPCFilter wrote, one block at a time
    :return iterator over numpy arrays with one record per point
    """
    types = {"float": "<f4", "uchar": "u1"}
    fields = []
    with open(path, "rb") as f:
        line = f.readline().strip()
        while line != b"end_header":
            if not line:
                raise IOError("Cannot find end_header field. Invalid PLY?")
            if line.startswith(b"property "):
                _, field_type, name = line.decode("ascii").split(" ")
                fields.append((name, types[field_type]))
            line = f.readline().strip()

        while True:
            points = np.fromfile(f, dtype=fields, count=PLY_BLOCK_SIZE)
            if len(points) == 0:
                return
            yield points


def cut_below(ply_file, stats_file, min_height):
    """
    Leave out the points of a filtered point cloud that lie below a height,
    and write the spacing of the other points to the statistics file.
    Changes neither file when no point lies below the height, when fewer than
    three points would remain, or when it fails.
    """
    count = 0
    below = 0
    for points in read_filtered_ply(ply_file):
        count += len(points)
        below += int(np.count_nonzero(points["z"] < min_height))

    remaining = count - below
    if below > 0 and remaining < 3:
        log.WARNING("Height limit not used: only %s of %s points are above %.1f m" % (remaining, count, min_height))
        return
    if below == 0:
        log.INFO("Height limit: left out 0 of %s points, those below %.1f m" % (count, min_height))
        return

    cut_file = ply_file + ".cut"
    cut_stats_file = stats_file + ".cut"
    try:
        with open(cut_file, "wb") as out:
            with open(ply_file, "rb") as f:
                line = None
                while line != b"end_header\n":
                    line = f.readline()
                    if line.startswith(b"element vertex "):
                        line = b"element vertex %d\n" % remaining
                    out.write(line)
            for points in read_filtered_ply(ply_file):
                out.write(points[~(points["z"] < min_height)].tobytes())

        with open(stats_file) as f:
            stats = json.load(f)
        stats["spacing"] = estimate_spacing(cut_file, remaining)
        with open(cut_stats_file, "w") as f:
            json.dump(stats, f)

        os.replace(cut_file, ply_file)
        os.replace(cut_stats_file, stats_file)
    finally:
        for f in [cut_file, cut_stats_file]:
            if os.path.exists(f):
                os.remove(f)

    log.INFO("Height limit: left out %s of %s points, those below %.1f m" % (below, count, min_height))


def estimate_spacing(ply_file, count, samples=10000):
    """
    Estimate the spacing of a filtered point cloud the way FPCFilter does: the
    most frequent distance, in whole centimeters, from a point to the two
    nearest ones. FPCFilter divides their sum by three, and so does this.
    :param count number of points in the file, three or more
    """
    def xyz(points):
        return np.column_stack([points["x"], points["y"], points["z"]])

    chosen = np.sort(np.random.default_rng(0).integers(count, size=min(count, samples)))
    sampled = []
    start = 0
    for points in read_filtered_ply(ply_file):
        inside = chosen[(chosen >= start) & (chosen < start + len(points))]
        sampled.append(xyz(points[inside - start]))
        start += len(points)
    sampled = np.concatenate(sampled)

    # A tree of one block at a time, because a tree of the whole cloud can
    # take more memory than the machine has. The nearest is the point itself.
    nearest = np.full((len(sampled), 3), np.inf)
    for points in read_filtered_ply(ply_file):
        distances, _ = cKDTree(xyz(points)).query(sampled, k=3)
        nearest = np.sort(np.hstack([nearest, distances]), axis=1)[:, :3]

    centimeters = np.ceil(nearest[:, 1:].sum(axis=1) / 3 * 100)
    values, frequency = np.unique(centimeters, return_counts=True)
    return float(values[np.argmax(frequency)]) / 100


def get_spacing(stats_file, resolution_fallback=5.0):
    def fallback():
        log.WARNING("Cannot read %s, falling back to resolution estimate" % stats_file)
        return (resolution_fallback / 100.0) / 2.0

    if not os.path.isfile(stats_file):
        return fallback()
    
    with open(stats_file, 'r') as f:
        j = json.loads(f.read())
        if "spacing" in j:
            d = j["spacing"]
            if d > 0:
                return round(d, 3)
            else:
                return fallback()
        else:
            return fallback()

def export_info_json(pointcloud_path, info_file_path):
    system.run('pdal info --dimensions "X,Y,Z" "{0}" > "{1}"'.format(pointcloud_path, info_file_path))


def export_summary_json(pointcloud_path, summary_file_path):
    system.run('pdal info --summary "{0}" > "{1}"'.format(pointcloud_path, summary_file_path))

def get_extent(input_point_cloud):
    fd, json_file = tempfile.mkstemp(suffix='.json')
    os.close(fd)
    
    # Get point cloud extent
    fallback = False

    # We know PLY files do not have --summary support
    if input_point_cloud.lower().endswith(".ply"):
        fallback = True
        run('pdal info "{0}" > "{1}"'.format(input_point_cloud, json_file))

    try:
        if not fallback:
            run('pdal info --summary "{0}" > "{1}"'.format(input_point_cloud, json_file))
    except:
        fallback = True
        run('pdal info "{0}" > "{1}"'.format(input_point_cloud, json_file))

    bounds = {}
    with open(json_file, 'r') as f:
        result = json.loads(f.read())
        
        if not fallback:
            summary = result.get('summary')
            if summary is None: raise Exception("Cannot compute summary for %s (summary key missing)" % input_point_cloud)
            bounds = summary.get('bounds')
        else:
            stats = result.get('stats')
            if stats is None: raise Exception("Cannot compute bounds for %s (stats key missing)" % input_point_cloud)
            bbox = stats.get('bbox')
            if bbox is None: raise Exception("Cannot compute bounds for %s (bbox key missing)" % input_point_cloud)
            native = bbox.get('native')
            if native is None: raise Exception("Cannot compute bounds for %s (native key missing)" % input_point_cloud)
            bounds = native.get('bbox')

        if bounds is None: raise Exception("Cannot compute bounds for %s (bounds key missing)" % input_point_cloud)
        
        if bounds.get('maxx', None) is None or \
            bounds.get('minx', None) is None or \
            bounds.get('maxy', None) is None or \
            bounds.get('miny', None) is None or \
            bounds.get('maxz', None) is None or \
            bounds.get('minz', None) is None:
            raise Exception("Cannot compute bounds for %s (invalid keys) %s" % (input_point_cloud, str(bounds)))
            
    os.remove(json_file)
    return bounds


def merge(input_point_cloud_files, output_file, rerun=False):
    num_files = len(input_point_cloud_files)
    if num_files == 0:
        log.WARNING("No input point cloud files to process")
        return

    if io.file_exists(output_file):
        log.WARNING("Removing previous point cloud: %s" % output_file)
        os.remove(output_file)

    system.run(['lasmerge', '-i'] + input_point_cloud_files + ['-o', output_file])
   

def fast_merge_ply(input_point_cloud_files, output_file):
    # Assumes that all input files share the same header/content format
    # As the merge is a naive byte stream copy

    num_files = len(input_point_cloud_files)
    if num_files == 0:
        log.WARNING("No input point cloud files to process")
        return
    
    if io.file_exists(output_file):
        log.WARNING("Removing previous point cloud: %s" % output_file)
        os.remove(output_file)
    
    vertex_count = sum([ply_info(pcf)['vertex_count'] for pcf in input_point_cloud_files])
    master_file = input_point_cloud_files[0]
    with open(output_file, "wb") as out:
        with open(master_file, "r", errors="ignore") as fhead:
            # Copy header
            line = fhead.readline()
            out.write(line.encode('utf8'))

            i = 0
            while line.strip().lower() != "end_header":
                line = fhead.readline()
                
                # Intercept element vertex field
                if line.lower().startswith("element vertex "):
                    out.write(("element vertex %s\n" % vertex_count).encode('utf8'))
                else:
                    out.write(line.encode('utf8'))

                i += 1
                if i > 100:
                    raise IOError("Cannot find end_header field. Invalid PLY?")
            
        for ipc in input_point_cloud_files:
            i = 0
            with open(ipc, "rb") as fin:
                # Skip header
                line = fin.readline()
                while line.strip().lower() != b"end_header":
                    line = fin.readline()

                    i += 1
                    if i > 100:
                        raise IOError("Cannot find end_header field. Invalid PLY?")
                
                # Write fields
                out.write(fin.read())
    
    return output_file


def merge_ply(input_point_cloud_files, output_file, dims=None):
    num_files = len(input_point_cloud_files)
    if num_files == 0:
        log.WARNING("No input point cloud files to process")
        return

    cmd = [
        'pdal',
        'merge',
        '--writers.ply.sized_types=false',
        '--writers.ply.storage_mode="little endian"',
        ('--writers.ply.dims="%s"' % dims) if dims is not None else '',
        ' '.join(map(double_quote, input_point_cloud_files + [output_file])),
    ]

    system.run(' '.join(cmd))

def post_point_cloud_steps(args, tree, rerun=False):
    # Classify and rectify before generating derivate files
    if args.pc_classify:
        pc_classify_marker = os.path.join(tree.odm_georeferencing, 'pc_classify_done.txt')

        if not io.file_exists(pc_classify_marker) or rerun:
            log.INFO("Classifying {} using Simple Morphological Filter (1/2)".format(tree.odm_georeferencing_model_laz))
            commands.classify(tree.odm_georeferencing_model_laz,
                                args.smrf_scalar, 
                                args.smrf_slope, 
                                args.smrf_threshold, 
                                args.smrf_window
                            )

            log.INFO("Classifying {} using OpenPointClass (2/2)".format(tree.odm_georeferencing_model_laz))
            classify(tree.odm_georeferencing_model_laz, args.max_concurrency)

            with open(pc_classify_marker, 'w') as f:
                f.write('Classify: smrf\n')
                f.write('Scalar: {}\n'.format(args.smrf_scalar))
                f.write('Slope: {}\n'.format(args.smrf_slope))
                f.write('Threshold: {}\n'.format(args.smrf_threshold))
                f.write('Window: {}\n'.format(args.smrf_window))

    # XYZ point cloud output
    if args.pc_csv:
        log.INFO("Creating CSV file (XYZ format)")
        
        if not io.file_exists(tree.odm_georeferencing_xyz_file) or rerun:
            system.run("pdal translate -i \"{}\" "
                "-o \"{}\" "
                "--writers.text.format=csv "
                "--writers.text.order=\"X,Y,Z\" "
                "--writers.text.keep_unspecified=false ".format(
                    tree.odm_georeferencing_model_laz,
                    tree.odm_georeferencing_xyz_file))
        else:
            log.WARNING("Found existing CSV file %s" % tree.odm_georeferencing_xyz_file)

    # LAS point cloud output
    if args.pc_las:
        log.INFO("Creating LAS file")
        
        if not io.file_exists(tree.odm_georeferencing_model_las) or rerun:
            system.run("pdal translate -i \"{}\" "
                "-o \"{}\" ".format(
                    tree.odm_georeferencing_model_laz,
                    tree.odm_georeferencing_model_las))
        else:
            log.WARNING("Found existing LAS file %s" % tree.odm_georeferencing_model_las)

    # EPT point cloud output
    if args.pc_ept:
        log.INFO("Creating Entwine Point Tile output")
        entwine.build([tree.odm_georeferencing_model_laz], tree.entwine_pointcloud, max_concurrency=args.max_concurrency, rerun=rerun)

    # COPC point clouds
    if args.pc_copc:
        log.INFO("Creating Cloud Optimized Point Cloud (COPC)")

        copc_output = io.related_file_path(tree.odm_georeferencing_model_laz, postfix=".copc")
        entwine.build_copc([tree.odm_georeferencing_model_laz], copc_output, convert_rgb_8_to_16=True)