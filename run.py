#!/usr/bin/python3

# Basic check
import sys
if sys.version_info.major < 3:
    print("AIDM needs Python 3, but it was launched with Python 2. Run it with: python3 run.py ...")
    sys.exit(1)

# Stop on CPUs older than the build target, before importing compiled tools
from modules import cpu
cpu.check()

import os
# The engine, its commands and its submodels read and write every text file as UTF-8.
# run.sh and run.bat set the mode. A start that gives none gets it here, and every
# child Python reads the variable.
os.environ["PYTHONUTF8"] = "1"
if not sys.flags.utf8_mode:
    argv = [sys.executable, "-X", "utf8"] + sys.argv
    if sys.platform == "win32":
        # On Windows os.execv does not replace the process or keep its exit code.
        import subprocess
        sys.exit(subprocess.call(argv))
    os.execv(sys.executable, argv)

from modules import log
from modules import config
from modules import system
from modules import io
from modules import image_files
from modules.progress import progressbc
from modules.utils import get_processing_results_paths, rm_r
from modules.arghelpers import args_to_dict, save_opts, find_rerun_stage, has_explicit_rerun
from modules.journal import RunJournal
from modules.osfm import OSFMContext

from stages.odm_app import ODMApp



if __name__ == '__main__':
    args = config.config()

    log.INFO('Initializing %s - %s' % (log.get_version_string(), system.now()))

    progressbc.set_project_name(args.name)
    args.project_path = os.path.join(args.project_path, args.name)

    if not io.dir_exists(args.project_path):
        log.ERROR('Directory %s does not exist.' % args.name)
        exit(1)

    try:
        system.check_project_path(args.project_path)
    except system.ExitException as e:
        log.ERROR(str(e))
        exit(1)

    opts_json = os.path.join(args.project_path, "options.json")
    journal = RunJournal(args.project_path, config.processopts)
    had_previous_run = os.path.isfile(opts_json) or journal.previous is not None
    split_input = journal.split_input or OSFMContext(os.path.join(args.project_path, "opensfm")).split_input()
    changed_stages = []
    auto_rerun_stage, opts_diff = find_rerun_stage(opts_json, args, config.rerun_stages, config.processopts, journal.options)

    # The images of a submodel come from its split job, which compares them itself
    image_changes = image_files.find_changes(args.project_path) if split_input is None else None
    if image_changes and has_explicit_rerun(args):
        log.WARNING("The images changed since the last run: %s" % image_changes)
        everything = args.rerun_all or (args.rerun_from == config.processopts and args.end_with == config.processopts[-1])
        if not everything:
            log.WARNING("Only the stages that you asked for run again. The results of the others are still those of the "
                        "old images. To compute everything from the new images, start again without --rerun and --rerun-from.")
    elif image_changes:
        log.INFO("The images changed since the last run: %s" % image_changes)
        auto_rerun_stage = config.processopts[config.processopts.index('dataset'):]

    if auto_rerun_stage is not None and len(auto_rerun_stage) > 0:
        log.INFO("Rerunning from: %s" % auto_rerun_stage[0])
        if split_input is None:
            args.rerun_from = auto_rerun_stage
            # This run does not replace the results after --end-with, and the next
            # one could not tell that they belong to the old options or images
            after_end = config.processopts[config.processopts.index(args.end_with) + 1:]
            changed_stages = [s for s in auto_rerun_stage if s in after_end]
        else:
            # A rerun of opensfm deletes its folder, and a submodel cannot
            # make again what its split job put there
            changed_stages = auto_rerun_stage

    # Print args
    args_dict = args_to_dict(args)
    log.INFO('==============')
    for k in args_dict.keys():
        log.INFO('%s: %s%s' % (k, args_dict[k], ' [changed]' if k in opts_diff else ''))
    log.INFO('==============')
    

    # Before anything is deleted or written, so that a stop is noticed from here on
    if args.rerun_all:
        rerun = config.processopts
    elif args.rerun:
        rerun = [args.rerun]
    else:
        rerun = args.rerun_from or []
    journal.start(args, rerun, changed_stages, split_input)

    # If user asks to rerun everything, delete all of the existing progress directories.
    if args.rerun_all:
        log.INFO("Rerun all -- Removing old data")
        for d in [os.path.join(args.project_path, p) for p in get_processing_results_paths()] + [
                  os.path.join(args.project_path, "odm_meshing"),
                  os.path.join(args.project_path, "opensfm"),
                  os.path.join(args.project_path, "odm_texturing_25d"),
                  os.path.join(args.project_path, "odm_filterpoints"),
                  os.path.join(args.project_path, "submodels")]:
            rm_r(d)

    app = ODMApp(args, journal, bool(opts_diff), had_previous_run=had_previous_run)
    retcode = app.execute()

    if retcode == 0:
        save_opts(opts_json, args)
        journal.close()
    
    # Do not show end message for local submodels runs
    if retcode == 0 and not "submodels" in args.project_path:
        log.INFO('AIDM finished - %s' % system.now())
    else:
        exit(retcode)