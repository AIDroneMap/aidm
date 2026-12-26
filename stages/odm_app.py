import json, os, traceback, sys

from modules import context
from modules import get_image_size
from modules import types
from modules import io
from modules import system
from modules import log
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


def _saved_photo_dirs(project_path):
    """Return the project folder and any local submodel folders inside it."""
    dirs = [project_path]
    submodels_dir = os.path.join(project_path, "submodels")
    if os.path.isdir(submodels_dir) and not os.path.islink(submodels_dir):
        for name in sorted(os.listdir(submodels_dir)):
            path = os.path.join(submodels_dir, name)
            if name.startswith("submodel_") and os.path.isdir(path) and not os.path.islink(path):
                dirs.append(path)
    return dirs


def _has_invalid_saved_photo(project_path):
    """Return True if a saved photo list names a photo the engine leaves out."""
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

    for target in _saved_photo_dirs(project_path):
        db_path = os.path.join(target, "images.json")
        if os.path.isfile(db_path):
            images_dir = os.path.join(target, "images")
            try:
                with open(db_path, "r") as f:
                    entries = json.load(f)
                if isinstance(entries, list):
                    for entry in entries:
                        if isinstance(entry, dict) and isinstance(entry.get("filename"), str):
                            check(images_dir, entry["filename"])
            except (OSError, ValueError):
                pass

        opensfm_dir = os.path.join(target, "opensfm")
        list_path = os.path.join(opensfm_dir, "image_list.txt")
        if os.path.isfile(list_path):
            with open(list_path, "r") as f:
                for line in f.read().splitlines():
                    if line:
                        check(opensfm_dir, line)

    return invalid


class ODMApp:
    def __init__(self, args, journal=None, options_changed=False):
        """
        Initializes the application and defines the application pipeline stages
        :param journal RunJournal that has been started for this run
        :param options_changed True if the options are not those of the last run
        """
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
                
    def take_over_finished_submodel(self):
        """
        A submodel that ended well has no journal. After a stop before the
        split job recorded that end, the submodel starts again, and
        --optimize-disk-space has deleted what its stages from opensfm to
        odm_georeferencing pass on.
        """
        opensfm = next(s for s in self.stages if s.name == "opensfm")
        octx = OSFMContext(opensfm.path("opensfm"))
        if self.journal is None or self.journal.split_input is None or self.journal.previous is not None or \
           not io.file_exists(opensfm.path("options.json")) or io.file_exists(octx.path("tracks.csv")):
            return

        finished = []
        stage = opensfm
        while stage.name != "odm_dem":
            if stage.name not in self.journal.stale and not stage.rerun() and (stage is opensfm or stage.has_results()):
                finished.append(stage.name)
            stage = stage.next_stage
        self.journal.take_as_finished(finished)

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

    def execute(self):
        try:
            if self.journal is not None and _has_invalid_saved_photo(self.project_path):
                split_input = self.journal.split_input or OSFMContext(os.path.join(self.project_path, "opensfm")).split_input()
                if split_input is not None:
                    raise system.ExitException(
                        "A saved photo list in this submodel names a photo that will not be used. "
                        "Run the parent job again to rebuild the submodels."
                    )
                self.journal.invalidate(None)
            self.take_over_finished_submodel()
            self.discard_stale()
            self.first_stage.run()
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
