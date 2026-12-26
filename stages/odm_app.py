import json, os, re, traceback, sys

from modules import context
from modules import get_image_size
from modules import osfm
from modules import types
from modules import io
from modules import system
from modules import log
from modules.arghelpers import has_explicit_rerun
from modules.journal import exists_any
from modules.osfm import OSFMContext

from stages.dataset import ODMLoadDatasetStage
from stages.run_opensfm import ODMOpenSfMStage
from stages.openmvs import ODMOpenMVSStage
from stages.odm_meshing import ODMeshingStage
from stages.mvstex import ODMMvsTexStage
from stages.odm_georeferencing import ODMGeoreferencingStage
from stages.odm_orthophoto import ODMOrthoPhotoStage
from stages.odm_dem import ODMDEMStage
from stages.odm_filterpoints import ODMFilterPoints
from stages.splitmerge import ODMSplitStage, ODMMergeStage

from stages.odm_report import ODMReport
from stages.odm_postprocess import ODMPostProcess


def _is_vsi_path(path):
    return path.lower().startswith("/vsi")


def _saved_photo_dirs(project_path, include_submodels=True):
    """Return the project folder and optionally any local submodel folders inside it."""
    dirs = [project_path]
    if not include_submodels:
        return dirs
    submodels_dir = os.path.join(project_path, "submodels")
    if os.path.isdir(submodels_dir) and not os.path.islink(submodels_dir):
        for name in sorted(os.listdir(submodels_dir)):
            path = os.path.join(submodels_dir, name)
            if name.startswith("submodel_") and os.path.isdir(path) and not os.path.islink(path):
                dirs.append(path)
    return dirs


def _submodel_replaces_db(submodel_path):
    """Return True if a submodel's own journal will replace images.json on restart."""
    journal_path = os.path.join(submodel_path, "unfinished_run.json")
    if not os.path.isfile(journal_path):
        return False
    try:
        with open(journal_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return True
    if not isinstance(state, dict):
        return True
    return (
        state.get("stage") == "dataset"
        or "dataset" in (state.get("stale") or ())
        or "dataset" in (state.get("rerun") or ())
    )


def _has_invalid_saved_photo(project_path, skip_project_db=False, skip_project_list=False,
                             skip_submodels=False, skip_submodel_db=None):
    """Return True if a saved photo list that this run keeps names a photo the engine leaves out."""
    invalid = False

    def check(base_dir, entry):
        nonlocal invalid
        photo_path = os.path.join(base_dir, entry)
        if os.path.isfile(photo_path):
            try:
                get_image_size.check_tiff(photo_path)
            except get_image_size.NotATiffError as e:
                log.WARNING("%s will not be used: %s" % (os.path.basename(entry), str(e)))
                invalid = True
        elif _is_vsi_path(photo_path):
            log.WARNING("%s will not be used: it is not a file" % os.path.basename(entry))
            invalid = True

    for target in _saved_photo_dirs(project_path, include_submodels=not skip_submodels):
        is_project = target == project_path
        skip_db = skip_project_db if is_project else (skip_submodel_db is not None and skip_submodel_db(target))
        if not skip_db:
            db_path = os.path.join(target, "images.json")
            if os.path.isfile(db_path):
                images_dir = os.path.join(target, "images")
                try:
                    with open(db_path, "r") as f:
                        entries = json.load(f)
                except (OSError, ValueError) as e:
                    raise system.ExitException("Cannot read saved photo list %s: %s" % (db_path, str(e)))
                if isinstance(entries, list):
                    for entry in entries:
                        if isinstance(entry, dict) and isinstance(entry.get("filename"), str):
                            check(images_dir, entry["filename"])

        if not (is_project and skip_project_list):
            opensfm_dir = os.path.join(target, "opensfm")
            list_path = os.path.join(opensfm_dir, "image_list.txt")
            if os.path.isfile(list_path):
                try:
                    with open(list_path, "r") as f:
                        lines = f.read().splitlines()
                except (OSError, ValueError) as e:
                    raise system.ExitException("Cannot read saved photo list %s: %s" % (list_path, str(e)))
                for line in lines:
                    if line:
                        check(opensfm_dir, line)

    return invalid


ORTHOPHOTO_OUTPUT_FILES = (
    "odm_orthophoto.tif",
    "odm_orthophoto.original.tif",
    "odm_orthophoto.png",
    "odm_orthophoto.pgw",
    "odm_orthophoto.wld",
    "odm_orthophoto.png.aux.xml",
    "odm_orthophoto.kmz",
    "odm_orthophoto_extent.dxf",
    "odm_orthophoto.tfw",
    "cutline.gpkg",
    "odm_orthophoto_cut.tif",
    "odm_orthophoto_feathered.tif",
    "odm_orthophoto_corners.txt",
    "odm_orthophoto_log.txt",
    "gdal_translate_log.txt",
)


ASCII_INT_RE = re.compile(r"^(?:0|[1-9][0-9]*)\Z")
TILE_FILE_RE = re.compile(r"^(?:0|[1-9][0-9]*)\.png\Z")

OPENMVS_OUTPUT_FILES = (
    "scene.mvs",
    "Densify.ini",
    "subscene-config.ini",
    "scene_dense.mvs",
    "scene_dense.ply",
    "scene_dense_dense_filtered.mvs",
    "scene_dense_dense_filtered.ply",
)

OPENMVS_SUBSCENE_RE = re.compile(
    r"^scene_[0-9]{4}(?:\.mvs|_dense\.mvs|_dense\.ply|_dense_dense_filtered\.ply)\Z"
)

OPENMVS_DEPTHMAP_RE = re.compile(
    r"^depth[0-9]{4,}\.(?:(?:geo\.|filtered\.)?dmap|filtered\.cmap)\Z"
)

ENTWINE_DATA_RE = re.compile(r"^[0-9]+-[0-9]+-[0-9]+-[0-9]+\.laz\Z")
ENTWINE_HIERARCHY_RE = re.compile(r"^[0-9]+-[0-9]+-[0-9]+-[0-9]+\.json\Z")
ENTWINE_SOURCE_FILES = ("manifest.json", "odm_georeferenced_model.json")

TEXTURING_OUTPUT_FILES = (
    "odm_textured_model_geo.obj",
    "odm_textured_model_geo.mtl",
    "odm_textured_model_geo.conf",
    "odm_textured_model_geo.glb",
    "odm_textured_model_geo_labeling.vec",
    "odm_textured_model_geo_data_costs.spt",
    "odm_textured_model_geo_unaligned.obj",
    "odm_textured_model.mtl",
)

TEXTURING_MAP_RE = re.compile(
    r"^odm_textured_model_geo_material[0-9]{4,}_map_Kd\.(?:png|tif)\Z"
)


def _dir_has_matching_file(path, predicate):
    if not os.path.isdir(path):
        return False
    try:
        with os.scandir(path) as entries:
            return any(entry.is_file() and predicate(entry.name) for entry in entries)
    except OSError:
        return False


def _has_openmvs_outputs(path):
    """True if path holds OpenMVS files written by ODMOpenMVSStage."""
    if _dir_has_matching_file(path, lambda name: name in OPENMVS_OUTPUT_FILES or OPENMVS_SUBSCENE_RE.match(name)):
        return True
    return _dir_has_matching_file(os.path.join(path, "depthmaps"), OPENMVS_DEPTHMAP_RE.match)


def _has_entwine_outputs(path):
    """True if path holds EPT artifacts written by entwine."""
    return (
        _dir_has_matching_file(path, lambda name: name in ("ept.json", "ept-build.json"))
        or _dir_has_matching_file(os.path.join(path, "ept-data"), ENTWINE_DATA_RE.match)
        or _dir_has_matching_file(os.path.join(path, "ept-hierarchy"), ENTWINE_HIERARCHY_RE.match)
        or _dir_has_matching_file(os.path.join(path, "ept-sources"), lambda name: name in ENTWINE_SOURCE_FILES)
    )


def _has_codem_outputs(path):
    """True if path holds alignment stats written by compute_alignment_matrix."""
    return os.path.isfile(os.path.join(path, "registration.json"))


def _has_3d_tiles_outputs(path):
    """True if path holds 3D Tiles artifacts written by build_3dtiles."""
    return (
        os.path.isfile(os.path.join(path, "model", "tileset.json"))
        or os.path.isfile(os.path.join(path, "pointcloud", "tileset.json"))
        or _has_entwine_outputs(os.path.join(path, "pointcloud", "entwine"))
    )


def _has_tile_outputs(path):
    """True if path holds a <z>/<x>/<y>.png tile written by StaticTiler."""
    if not os.path.isdir(path):
        return False
    for root, dirs, files in os.walk(path):
        rel = os.path.relpath(root, path)
        if rel == ".":
            dirs[:] = [d for d in dirs if ASCII_INT_RE.match(d)]
            continue
        parts = rel.split(os.sep)
        if len(parts) == 1:
            dirs[:] = [d for d in dirs if ASCII_INT_RE.match(d)]
        elif len(parts) == 2:
            dirs[:] = []
            if any(TILE_FILE_RE.match(name) for name in files):
                return True
    return False


def _has_texturing_outputs(path):
    """True if path holds texturing files written by ODMMvsTexStage, alignment, or glTF export."""
    if not os.path.isdir(path):
        return False
    for root, dirs, files in os.walk(path):
        if root != path:
            dirs[:] = []
        if any(name in TEXTURING_OUTPUT_FILES or TEXTURING_MAP_RE.match(name) for name in files):
            return True
    return False


def _rel_path(project_path, path, is_dir=False):
    rel = os.path.relpath(path, project_path).replace(os.sep, "/")
    return rel + "/" if is_dir else rel


def find_earlier_run_outputs(args, outputs):
    """
    Return project-relative paths of engine outputs that exist on disk but are
    not made by the options of this run. Folders are reported once with a
    trailing slash.
    """
    tree = outputs.get('tree')
    if tree is None:
        return []

    project_path = args.project_path
    reconstruction = outputs.get('reconstruction')
    is_large = bool(outputs.get('large'))
    submodel_run = osfm.is_submodel(tree.opensfm)
    is_georef = reconstruction is not None and reconstruction.is_georeferenced()
    has_gcp = reconstruction is not None and reconstruction.has_gcp()
    has_bounds = (
        args.crop > 0
        or bool(args.boundary)
        or 'boundary' in outputs
        or (is_georef and bool(args.auto_boundary))
    )
    # DEM and orthophoto cropping require --crop or --boundary, not --auto-boundary alone
    keep_original = (args.crop > 0 or bool(args.boundary)) and not args.optimize_disk_space

    makes_pc = (not is_large) or args.merge in ('all', 'pointcloud')
    makes_dem_stage = (not is_large) or args.merge in ('all', 'dem')
    makes_ortho = (not args.skip_orthophoto) and ((not is_large) or args.merge in ('all', 'orthophoto'))
    makes_dsm = makes_dem_stage and (args.dsm or (not is_large and args.dtm and args.dem_euclidean_map))
    makes_dtm = makes_dem_stage and args.dtm
    makes_3d = (not is_large) and (not args.skip_3dmodel)
    makes_25d = (not is_large) and (not args.use_3dmesh)
    makes_report = (not is_large) and (not args.skip_report)

    found = []

    def check_file(expected, path):
        if not expected and os.path.isfile(path):
            found.append(_rel_path(project_path, path))

    def check_dir(expected, path, has_outputs):
        if not expected and has_outputs(path):
            found.append(_rel_path(project_path, path, is_dir=True))

    # OpenMVS intermediate outputs when --fast-orthophoto skips dense reconstruction
    check_dir(is_large or not args.fast_orthophoto, tree.openmvs, _has_openmvs_outputs)

    # Meshing
    check_file(makes_3d, tree.odm_mesh)
    check_file(makes_25d, tree.odm_25dmesh)

    # Texturing and glTF binary
    textured_3d_obj = os.path.join(tree.odm_texturing, tree.odm_textured_model_obj)
    textured_3d_glb = os.path.join(tree.odm_texturing, tree.odm_textured_model_glb)
    textured_25d_glb = os.path.join(tree.odm_25dtexturing, tree.odm_textured_model_glb)

    if not makes_3d:
        check_dir(False, tree.odm_texturing, _has_texturing_outputs)
    else:
        check_file(args.gltf, textured_3d_glb)

    if not makes_25d:
        check_dir(False, tree.odm_25dtexturing, _has_texturing_outputs)
    else:
        makes_25d_glb = args.gltf and (not makes_3d or not os.path.isfile(textured_3d_obj))
        check_file(makes_25d_glb, textured_25d_glb)

    # Georeferencing and point clouds
    check_file(has_gcp, tree.odm_georeferencing_gcp_utm)
    for ext in ("gpkg", "gml", "geojson", "zip"):
        check_file(not is_large and has_gcp, tree.path("odm_georeferencing", "ground_control_points.%s" % ext))

    check_file(makes_pc, tree.odm_georeferencing_model_laz)
    check_file(makes_pc and args.pc_classify, tree.path("odm_georeferencing", "pc_classify_done.txt"))
    check_file(makes_pc and args.pc_csv, tree.odm_georeferencing_xyz_file)
    check_file(makes_pc and args.pc_las, tree.odm_georeferencing_model_las)
    check_dir(makes_pc and args.pc_ept, tree.entwine_pointcloud, _has_entwine_outputs)
    check_file(makes_pc and args.pc_copc, io.related_file_path(tree.odm_georeferencing_model_laz, postfix=".copc"))

    check_file(is_large or (is_georef and has_bounds), tree.path("odm_georeferencing", "odm_georeferenced_model.bounds.gpkg"))
    check_file(not is_large and is_georef and has_bounds, tree.path("odm_georeferencing", "odm_georeferenced_model.bounds.geojson"))

    makes_align = (not is_large) and (tree.odm_align_file is not None)
    check_file(makes_align, tree.odm_georeferencing_alignment_matrix)
    check_dir(makes_align, tree.path("opensfm", "stats", "codem"), _has_codem_outputs)

    # DEMs and DEM tiles
    check_file(makes_dsm, tree.path("odm_dem", "dsm.tif"))
    check_file(not is_large and makes_dsm and args.dem_euclidean_map, tree.path("odm_dem", "dsm.euclideand.tif"))
    check_file(makes_dsm and keep_original, tree.path("odm_dem", "dsm.original.tif"))
    check_file(makes_dtm, tree.path("odm_dem", "dtm.tif"))
    check_file(not is_large and makes_dtm and args.dem_euclidean_map, tree.path("odm_dem", "dtm.euclideand.tif"))
    check_file(makes_dtm and keep_original, tree.path("odm_dem", "dtm.original.tif"))
    check_dir(makes_dsm and args.tiles, tree.path("dsm_tiles"), _has_tile_outputs)
    check_dir(makes_dtm and args.tiles, tree.path("dtm_tiles"), _has_tile_outputs)

    # Orthophoto and orthophoto tiles
    if not makes_ortho:
        has_ortho = any(os.path.isfile(os.path.join(tree.odm_orthophoto, name)) for name in ORTHOPHOTO_OUTPUT_FILES)
        if has_ortho:
            found.append(_rel_path(project_path, tree.odm_orthophoto, is_dir=True))
    else:
        makes_png = is_georef and args.orthophoto_png
        for name in ("odm_orthophoto.png", "odm_orthophoto.pgw", "odm_orthophoto.wld", "odm_orthophoto.png.aux.xml"):
            check_file(makes_png, os.path.join(tree.odm_orthophoto, name))
        check_file(is_georef and args.orthophoto_kmz, os.path.join(tree.odm_orthophoto, "odm_orthophoto.kmz"))
        check_file(not is_large and is_georef and args.orthophoto_cutline, os.path.join(tree.odm_orthophoto, "cutline.gpkg"))
        makes_cutline_rasters = not is_large and is_georef and args.orthophoto_cutline and submodel_run
        check_file(makes_cutline_rasters, os.path.join(tree.odm_orthophoto, "odm_orthophoto_cut.tif"))
        check_file(makes_cutline_rasters, os.path.join(tree.odm_orthophoto, "odm_orthophoto_feathered.tif"))
        check_file(is_georef and keep_original, os.path.join(tree.odm_orthophoto, "odm_orthophoto.original.tif"))
    check_dir(makes_ortho and is_georef and args.tiles, tree.orthophoto_tiles, _has_tile_outputs)

    # Report
    check_file(makes_report, os.path.join(tree.odm_report, "report.pdf"))
    check_file(makes_report, os.path.join(tree.odm_report, "stats.json"))
    check_file(makes_report and args.dsm, tree.path("odm_dem", "dsm.preview.tif.aux.xml"))
    check_file(makes_report and args.dtm, tree.path("odm_dem", "dtm.preview.tif.aux.xml"))
    check_file(makes_report and args.dsm, tree.path("opensfm", "stats", "dsm.png"))
    check_file(makes_report and args.dsm, tree.path("opensfm", "stats", "dsm.png.aux.xml"))
    check_file(makes_report and args.dtm, tree.path("opensfm", "stats", "dtm.png"))
    check_file(makes_report and args.dtm, tree.path("opensfm", "stats", "dtm.png.aux.xml"))

    # 3D Tiles
    check_dir(bool(getattr(args, '3d_tiles', False)), tree.ogc_tiles, _has_3d_tiles_outputs)

    return found


class ODMApp:
    def __init__(self, args, journal=None, options_changed=False, had_previous_run=False):
        """
        Initializes the application and defines the application pipeline stages
        :param journal RunJournal that has been started for this run
        :param options_changed True if the options are not those of the last run
        :param had_previous_run True if the project folder had a previous run
        """
        self.args = args
        self.had_previous_run = had_previous_run
        json_log_paths = [os.path.join(args.project_path, "log.json")]

        if args.copy_to:
            json_log_paths.append(args.copy_to)

        log.logger.init_json_output(json_log_paths, args)
        
        dataset = ODMLoadDatasetStage('dataset', args, progress=5.0)
        split = ODMSplitStage('split', args, progress=75.0)
        merge = ODMMergeStage('merge', args, progress=100.0)
        opensfm = ODMOpenSfMStage('opensfm', args, progress=25.0)
        openmvs = ODMOpenMVSStage('openmvs', args, progress=50.0)
        filterpoints = ODMFilterPoints('odm_filterpoints', args, progress=52.0)
        meshing = ODMeshingStage('odm_meshing', args, progress=60.0,
                                    max_vertex=args.mesh_size,
                                    oct_tree=max(1, min(14, args.mesh_octree_depth)),
                                    samples=1.0,
                                    point_weight=4.0,
                                    max_concurrency=args.max_concurrency)
        texturing = ODMMvsTexStage('mvs_texturing', args, progress=70.0)
        georeferencing = ODMGeoreferencingStage('odm_georeferencing', args, progress=80.0,
                                                    gcp_file=args.gcp)
        dem = ODMDEMStage('odm_dem', args, progress=90.0,
                            max_concurrency=args.max_concurrency)
        orthophoto = ODMOrthoPhotoStage('odm_orthophoto', args, progress=98.0)
        report = ODMReport('odm_report', args, progress=99.0)
        postprocess = ODMPostProcess('odm_postprocess', args, progress=100.0)
        

        self.project_path = args.project_path
        self.journal = journal
        self.stages = [dataset, split, merge, opensfm, openmvs, filterpoints, meshing, texturing,
                       georeferencing, dem, orthophoto, report, postprocess]
        for stage in self.stages:
            stage.journal = journal
            stage.options_changed = options_changed

        # Normal pipeline
        self.first_stage = dataset

        dataset.connect(split) \
                .connect(merge) \
                .connect(opensfm)

        if args.fast_orthophoto:
            opensfm.connect(filterpoints)
        else:
            opensfm.connect(openmvs) \
                   .connect(filterpoints)
        
        filterpoints \
            .connect(meshing) \
            .connect(texturing) \
            .connect(georeferencing) \
            .connect(dem) \
            .connect(orthophoto) \
            .connect(report) \
            .connect(postprocess)
                
    def make_deleted_files_again(self):
        """
        Tell the files that --optimize-disk-space deleted from missing results.
        The stages from opensfm to odm_georeferencing pass such files on. When
        all of them are finished, none is missing. When one has to run again
        and its input is gone, all of them run again.
        """
        opensfm = next(s for s in self.stages if s.name == "opensfm")
        octx = OSFMContext(opensfm.path("opensfm"))
        if self.journal is None or not io.file_exists(octx.recon_file()) or io.file_exists(octx.path("tracks.csv")) or \
           opensfm.rerun() or opensfm.name in self.journal.stale:
            return

        chain = [opensfm]
        while chain[-1].name != "odm_georeferencing":
            chain.append(chain[-1].next_stage)

        # The journal of a run that ended well is gone
        if self.journal.previous is None and io.file_exists(opensfm.path("options.json")):
            self.journal.take_as_finished([s.name for s in chain if s.name not in self.journal.stale and
                                           not s.rerun() and (s is opensfm or s.has_results())])

        # Only a split job can make again what it put in a submodel
        if self.journal.split_input is not None:
            return

        names = [s.name for s in self.stages]
        end = names.index(opensfm.args.rerun or opensfm.args.end_with)
        again = [s for s in chain if names.index(s.name) <= end and not s.is_finished()]
        maker_runs = {s.name for s in again}
        missing = [s.name for s in again for pattern, maker in s.needs.items()
                   if maker not in maker_runs and not exists_any(s.args.project_path, [pattern])]
        if not missing and opensfm not in again:
            return

        log.WARNING("The %s stage needs files that --optimize-disk-space deleted. All stages from opensfm on run again" %
                    (missing + [opensfm.name])[0])
        args = opensfm.args
        stale = []
        if has_explicit_rerun(args):
            # Leave the results that the user did not ask for
            end = names.index(args.rerun or args.rerun_from[0]) - 1
        else:
            # This run does not replace the results after --end-with, and they
            # belong to the old reconstruction
            stale = names[end + 1:]

        # As after a changed option, a stage replaces what it makes and leaves
        # what only the earlier options made
        again = names[names.index(opensfm.name):end + 1]
        args.rerun_from = again + [n for n in args.rerun_from or [] if n not in again]
        self.journal.run_again(again, stale)

    def discard_stale(self):
        """
        Deletes what the last run left unfinished, and everything made from it
        """
        if self.journal is None or not self.journal.stale:
            return

        log.INFO("Deleting the results of these stages, they will run again: %s" % ", ".join(self.journal.stale))
        for stage in self.stages:
            if stage.name in self.journal.stale:
                stage.discard()
        self.journal.discarded()

    def warn_earlier_run_outputs(self, outputs):
        """Log files and folders left from an earlier run that these options do not make."""
        for path in find_earlier_run_outputs(self.args, outputs):
            log.WARNING("%s is left from an earlier run and was not made with these options." % path)

    def _saved_photo_lists_to_skip(self):
        """Return (skip_project_db, skip_project_list, skip_submodels) for lists replaced before read."""
        stage_names = [s.name for s in self.stages]
        stages_by_name = {s.name: s for s in self.stages}
        last = self.args.rerun or self.args.end_with
        end_index = stage_names.index(last) if last in stage_names else len(stage_names) - 1

        def will_rerun(name):
            return stage_names.index(name) <= end_index and stages_by_name[name].rerun()

        # dataset.process() and dataset.discard() replace images.json before reading it.
        skip_project_db = will_rerun("dataset") or "dataset" in self.journal.stale

        # split.process() and split.discard() (before the submodels step) delete submodels/.
        split_stale_before_submodels = "split" in self.journal.stale and not self.journal.has_step("submodels")
        skip_submodels = will_rerun("split") or split_stale_before_submodels

        # A split parent skips the opensfm stage in merge, so only split replaces its list.
        # On a standalone project or submodel, rerunning opensfm replaces opensfm/image_list.txt.
        split_owns_opensfm = (
            self.journal.has_step("submodels")
            or os.path.isfile(os.path.join(self.project_path, "opensfm", "split_done.txt"))
        )
        is_split_parent = split_owns_opensfm or os.path.isdir(os.path.join(self.project_path, "submodels"))
        keeps_list = (
            self.journal.has_step("reconstruction")
            or "image_list.txt" in (self.journal.split_input or [])
        )
        discard_replaces_list = not keeps_list and (
            split_stale_before_submodels
            or ("opensfm" in self.journal.stale and not split_owns_opensfm)
        )
        skip_project_list = (
            will_rerun("split")
            or (will_rerun("opensfm") and not is_split_parent)
            or discard_replaces_list
        )

        # A submodel killed mid-dataset leaves a partial images.json that its next run replaces.
        def skip_submodel_db(path):
            name = os.path.basename(path)
            return (
                "split" in self.journal.stale
                and not self.journal.has_step("toolchain/" + name)
                and _submodel_replaces_db(path)
            )

        return skip_project_db, skip_project_list, skip_submodels, skip_submodel_db

    def execute(self):
        try:
            # Move the start back to opensfm first so a replaced image_list.txt is skipped.
            # make_deleted_files_again() reads no saved photo list and deletes no file.
            self.make_deleted_files_again()
            if self.journal is not None:
                skip_db, skip_list, skip_submodels, skip_submodel_db = self._saved_photo_lists_to_skip()
                if _has_invalid_saved_photo(self.project_path, skip_db, skip_list, skip_submodels, skip_submodel_db):
                    split_input = self.journal.split_input or OSFMContext(os.path.join(self.project_path, "opensfm")).split_input()
                    if split_input is not None:
                        raise system.ExitException(
                            "A saved photo list in this submodel names a photo that will not be used. "
                            "Run the parent job again to rebuild the submodels."
                        )
                    self.journal.invalidate(None)
            self.discard_stale()
            outputs = {}
            self.first_stage.run(outputs)
            if self.had_previous_run:
                self.warn_earlier_run_outputs(outputs)
            log.logger.log_json_success()
            return 0
        except system.SubprocessException as e:
            print("")
            print("===== Dumping Info for Geeks (developers need this to fix bugs) =====")
            print(str(e))
            stack_trace = traceback.format_exc()
            print(stack_trace)
            print("===== Done, human-readable information to follow... =====")
            print("")

            code = e.errorCode
            log.logger.log_json_stage_error(str(e), code, stack_trace)

            if code == 139 or code == 134 or code == 1 or code == 3221225477:
                # Segfault
                log.ERROR("Uh oh! Processing stopped because of strange values in the reconstruction. This is often a sign that the input data has some issues or the software cannot deal with it. Have you followed best practices for data acquisition? See https://docs.webodm.org/flying-tips/")
            elif code == 137 or code == 3221226505:
                log.ERROR("Whoops! You ran out of memory! Add more RAM to your computer, if you're using docker configure it to use more memory, for WSL2 make use of .wslconfig (https://docs.microsoft.com/en-us/windows/wsl/wsl-config#configure-global-options-with-wslconfig), resize your images, lower the quality settings or process the images using a cloud provider (e.g. https://webodm.net).")
            elif code == 132:
                log.ERROR("Oh no! It looks like your CPU is not supported (is it fairly old?). You can still use ODX, but you will need to build your own docker image. See https://github.com/WebODM/ODX#build-from-source")
            elif code == 3:
                log.ERROR("Can't find a program that is required for processing to run! Did you do a custom build of ODX? (cool!) Make sure that all programs required by ODX are in the right place and are built correctly.")
            else:
                log.ERROR("The program exited with a strange error code. Please report it")

            # TODO: more?

            return code
        except system.ExitException as e:
            log.ERROR(str(e))
            log.logger.log_json_stage_error(str(e), 1, traceback.format_exc())
            sys.exit(1)
        except Exception as e:
            log.logger.log_json_stage_error(str(e), 1, traceback.format_exc())
            raise e
        finally:
            log.logger.close()
