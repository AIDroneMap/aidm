import os, traceback, sys

from modules import context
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

    def execute(self):
        try:
            self.make_deleted_files_again()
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
