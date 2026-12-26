"""
Runs run.py in a process of its own that can be killed at any file operation.

The programs that need real images are replaced by small ones that write a
file made from the content of their inputs. The stages before the dense point
cloud run their own code. The later stages keep their own list of files and
their own clean up, and get a small process(). A file that was made from a
partial or outdated input is then different from that of an undisturbed run.
"""
import builtins
import hashlib
import json
import mmap
import os
import re
import runpy
import shlex
import shutil
import signal
import struct
import sys
import traceback
import zipfile
from unittest import mock

import piexif
from PIL import Image
from pyodm import Node
from pyodm.types import TaskStatus

from modules import config, gsd, multispectral, osfm, point_cloud, remote, system, types
from modules.journal import write_atomic
import stages.odm_app as odm_app

RUN_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run.py")

# Written by every start, or different for every start
IGNORED = {"log.json", "benchmark.txt", "options.json", "work.log"}


def read(path):
    with open(path) as f:
        return f.read()


def digest(*parts):
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:12]


def make_image(path, i, width=64):
    """A small image with the position and the time of number i"""
    gps = {
        piexif.GPSIFD.GPSLatitudeRef: "N",
        piexif.GPSIFD.GPSLatitude: ((45, 1), (0, 1), (i * 100, 100)),
        piexif.GPSIFD.GPSLongitudeRef: "E",
        piexif.GPSIFD.GPSLongitude: ((9, 1), (0, 1), (i * 100, 100)),
        piexif.GPSIFD.GPSAltitudeRef: 0,
        piexif.GPSIFD.GPSAltitude: (100, 1),
    }
    exif = piexif.dump({
        "0th": {piexif.ImageIFD.Make: "Test", piexif.ImageIFD.Model: "Camera"},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: "2026:01:01 10:00:%02d" % i,
                 piexif.ExifIFD.FocalLength: (10, 1),
                 piexif.ExifIFD.FocalLengthIn35mmFilm: 24},
        "GPS": gps})
    Image.new("RGB", (width, 48), (i * 10, 20, 30)).save(path, exif=exif)


def make_project(root, images=4):
    """A project of small images with a position"""
    images_dir = os.path.join(root, "images")
    os.makedirs(images_dir)
    for i in range(images):
        make_image(os.path.join(images_dir, "img_%d.jpg" % i), i)
    return root


def tree(root):
    """Content of every file of a project, by relative path"""
    result = {}
    for folder, dirs, files in os.walk(root):
        for name in files + [d for d in dirs if os.path.islink(os.path.join(folder, d))]:
            path = os.path.join(folder, name)
            relpath = os.path.relpath(path, root)
            if name in IGNORED or relpath.startswith("images" + os.sep):
                continue
            if os.path.islink(path):
                result[relpath] = "link to " + os.readlink(path)
            else:
                with open(path, "rb") as f:
                    result[relpath] = f.read().replace(os.path.realpath(root).encode(), b"ROOT")
    return result


def two_bands():
    """Take every second image as the green band, the primary one, of the image before it"""
    detect = types.ODM_Reconstruction.detect_multi_camera

    def detect_multi_camera(self):
        for i, photo in enumerate(sorted(self.photos, key=lambda p: p.filename)):
            photo.band_name, photo.band_index = (("Red", 1), ("Green", 2))[i % 2]
        return detect(self)

    def band_maps(multi_camera, primary):
        bands = {b["name"]: sorted(b["photos"], key=lambda p: p.filename) for b in multi_camera}
        pairs = list(zip(bands["Red"], bands["Green"]))
        return {r.filename: g for r, g in pairs}, {g.filename: [r] for r, g in pairs}

    types.ODM_Reconstruction.detect_multi_camera = detect_multi_camera
    multispectral.compute_band_maps = band_maps
    multispectral.compute_band_alignment = lambda *args, **kwargs: {
        "Red": lambda photo, image: "%s aligned as %s" % (image, photo.band_name)}


def relative_image_list():
    """Leave the path of the project out of the list of images, for a project that is copied"""
    setup = osfm.OSFMContext.setup

    def relative_setup(octx, *args, **kwargs):
        setup(octx, *args, **kwargs)
        path = octx.path("image_list.txt")
        write_atomic(path, "".join("images/%s\n" % os.path.basename(line) for line in read(path).split("\n") if line))

    osfm.OSFMContext.setup = relative_setup


def masks_and_frames():
    """
    Make a mask from the size of the image, and as many frames as the content
    of the video says. Both are what the engine adds to the images folder.
    """
    import stages.dataset as dataset

    class Masks:
        def __init__(self, model):
            pass

        def run_img(self, path, images_dir):
            mask = os.path.join(images_dir, os.path.splitext(os.path.basename(path))[0] + "_mask.png")
            write_atomic(mask, "mask of %s bytes" % os.path.getsize(path))
            return mask

    class Frames:
        def __init__(self, input, output, **kwargs):
            self.input, self.output = input, output

        def ProcessVideo(self):
            frames = []
            for video in self.input:
                name = os.path.splitext(os.path.basename(video))[0]
                count = int(read(video))
                for i in range(count):
                    frames.append(os.path.join(self.output, "%s_%d_%d.jpg" % (name, i, i * count)))
                    Image.new("RGB", (64, 48), (count, i, 0)).save(frames[-1])
            return frames

    dataset.ai.get_model = lambda *args: "model"
    dataset.BgFilter = Masks
    dataset.Video2Dataset = Frames
    dataset.extract_subtitles = lambda *args, **kwargs: None


TILESET = {"root": {"transform": [float(i == j) for i in range(4) for j in range(4)]}}


def textured_model_tiles():
    """Make the tileset of the model as Obj2Tiles does, and no point cloud tiles"""
    run = system.run

    def run_tiles(cmd, **kwargs):
        if isinstance(cmd, str) and cmd.startswith("Obj2Tiles "):
            output = shlex.split(cmd)[2]
            os.mkdir(output)
            with open(os.path.join(output, "tileset.json"), "w") as f:
                json.dump(TILESET, f)
        elif not (isinstance(cmd, str) and cmd.startswith("entwine ")):
            run(cmd, **kwargs)

    system.run = run_tiles


def cluster(remote_reconstruction=(), remote_toolchain=()):
    """
    Stand in for the task API of a cluster node. A task of the node is a run of
    the engine in a folder of its own, next to the project.
    :param remote_reconstruction, remote_toolchain submodels that the node processes
    """
    plan = {remote.ReconstructionTask: remote_reconstruction, remote.ToolchainTask: remote_toolchain}

    class NodeTask:
        def __init__(self, folder, outputs):
            self.uuid, self.folder, self.outputs = os.path.basename(folder), folder, outputs

        def info(self):
            return mock.Mock(status=TaskStatus.COMPLETED)

        def wait_for_completion(self, **kwargs):
            pass

        def download_assets(self, target, **kwargs):
            # The task API leaves out what the engine did not write
            for output in self.outputs:
                source = os.path.join(self.folder, output)
                if os.path.isdir(source):
                    shutil.copytree(source, os.path.join(target, output), dirs_exist_ok=True)
                elif os.path.exists(source):
                    os.makedirs(os.path.dirname(os.path.join(target, output)), exist_ok=True)
                    shutil.copyfile(source, os.path.join(target, output))

        def remove(self):
            return True

    class ClusterNode:
        host, port = "node.example.com", 80
        tasks = 0

        def info(self):
            return mock.Mock(engine="aidm", engine_version="1")

        def create_task(self, files, options, outputs, **kwargs):
            submodel = os.path.dirname(os.path.dirname(files[0]))
            ClusterNode.tasks += 1
            name = "task_%d" % ClusterNode.tasks
            nodes = os.path.join(submodel, "..", "..", "..", "nodes")
            folder = os.path.join(os.path.realpath(nodes), name)
            os.makedirs(os.path.join(folder, "images"))
            for path in files:
                if path.endswith("seed.zip"):
                    with zipfile.ZipFile(path) as seed:
                        seed.extractall(folder)
                else:
                    shutil.copy(path, os.path.join(folder, "images"))
            argv = []
            for option, value in options.items():
                argv += ["--" + option] + ([] if value is True else [str(value)])
            system.run([RUN_PY] + argv + ["--project-path", os.path.dirname(folder), name])
            return NodeTask(folder, outputs)

    def run(executor, task_class):
        # One submodel after the other, where the plan says
        for path in executor.project_paths:
            task = task_class(path, executor.node, executor.params)
            errors = []
            if os.path.basename(path) in plan[task_class]:
                task.process_remote(lambda error=None, partial=False: errors.append(error))
                executor.params["threads"].pop().join()
            else:
                task.process_local()
            for error in filter(None, errors):
                raise error

    # It runs for every submodel of a cluster, and needs real cameras
    osfm.OSFMContext.check_merge_partial_reconstructions = lambda octx: None
    Node.from_url = staticmethod(lambda url: ClusterNode())
    remote.LocalRemoteExecutor.run = run


class Engine:
    """Starts run.py on one project"""

    def __init__(self, project, fail_at=None, before_start=None):
        self.project = os.path.realpath(project)
        self.work_log = os.path.join(self.project, "work.log")
        self.fail_at = fail_at
        self.before_start = before_start
        self.operations = 0

    def start(self, *options, kill_at=None):
        """
        :param kill_at number of the file operation after which the process
            and all its children get a SIGKILL
        :return exit code, negative after a signal
        """
        counter = mmap.mmap(-1, 8)
        self.work = []
        if os.path.exists(self.work_log):
            os.remove(self.work_log)
        base, name = os.path.split(self.project)

        pid = os.fork()
        if pid == 0:
            os.setpgid(0, 0)
            self._child(["--project-path", base, "--sfm-no-partial"] + list(options) + [name], counter, kill_at)
        _, status = os.waitpid(pid, 0)

        self.operations = struct.unpack("q", counter[:8])[0]
        self.log = read(self.output)
        if os.path.exists(self.work_log):
            self.work = read(self.work_log).split()
            os.remove(self.work_log)
        return os.waitstatus_to_exitcode(status)

    @property
    def output(self):
        return self.project + ".log"

    def _child(self, argv, counter, kill_at):
        code = 1
        try:
            fd = os.open(self.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            os.dup2(fd, 1)
            os.dup2(fd, 2)
            sys.stdout = os.fdopen(1, "w", buffering=1)
            sys.stderr = sys.stdout
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            Fakes(self, counter, kill_at).install()
            if self.before_start:
                self.before_start()
            code = self._run(argv)
        except BaseException:
            traceback.print_exc()
        finally:
            sys.stdout.flush()
            os._exit(code)

    @staticmethod
    def _run(argv):
        config.args = None
        sys.argv = [RUN_PY] + argv
        try:
            runpy.run_path(RUN_PY, run_name="__main__")
        except SystemExit as e:
            return e.code or 0
        return 0


class Fakes:
    def __init__(self, engine, counter, kill_at):
        self.engine = engine
        self.counter = counter
        self.kill_at = kill_at

    def tick(self):
        """One file operation was done"""
        n = struct.unpack("q", self.counter[:8])[0] + 1
        self.counter[:8] = struct.pack("q", n)
        if n == self.kill_at:
            sys.stdout.flush()
            os.killpg(0, signal.SIGKILL)

    def worked(self, what):
        """Record that this work started"""
        fd = os.open(self.engine.work_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        os.write(fd, (what + "\n").encode())
        os.close(fd)
        if self.engine.fail_at == what:
            raise system.SubprocessException("Child returned 1", 1)

    def write(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content[:len(content) // 2])
            f.flush()
            self.tick()
            f.write(content[len(content) // 2:])
        self.tick()

    def install(self):
        real_open = builtins.open
        root = self.engine.project

        def ticking_open(file, mode="r", *args, **kwargs):
            f = real_open(file, mode, *args, **kwargs)
            if set(mode) & set("wax") and isinstance(file, (str, os.PathLike)) and os.path.realpath(file).startswith(root):
                self.tick()
            return f
        builtins.open = ticking_open

        def ticking(real):
            def call(*args, **kwargs):
                result = real(*args, **kwargs)
                self.tick()
                return result
            return call
        for name in ["replace", "rename", "remove", "unlink", "mkdir", "rmdir", "symlink"]:
            setattr(os, name, ticking(getattr(os, name)))
        # The order of the images must not depend on the order they were written in
        real_listdir = os.listdir
        os.listdir = lambda *args: sorted(real_listdir(*args))
        os.fsync = lambda fd: None
        os.sync = lambda: None

        system.run = self.run
        point_cloud.filter = self.filter_points
        point_cloud.ply_info = lambda path: {"vertex_count": 1}
        gsd.image_max_size = lambda *args, **kwargs: 1000
        osfm.undistort.run_dataset = self.undistort
        osfm.tools.load_reconstruction_shots = lambda meta_data: meta_data.get_submodel_paths()
        osfm.tools.align_reconstructions = lambda shots, *args: shots
        osfm.tools.apply_transformations = self.align
        osfm.OSFMContext.export_geocoords = lambda octx, proj4, offset, photos: self.export_geocoords(octx.opensfm_project_path)
        for name, stage in self.later_stages().items():
            setattr(odm_app, name, stage)

    def run(self, cmd, **kwargs):
        args = shlex.split(cmd) if isinstance(cmd, str) else [str(arg) for arg in cmd]
        if args[0] == RUN_PY:
            # The engine on a submodel: a child in the same process group
            pid = os.fork()
            if pid == 0:
                code = 1
                try:
                    code = self.engine._run(args[1:])
                except BaseException:
                    traceback.print_exc()
                finally:
                    os._exit(code)
            code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
            if code != 0:
                raise system.SubprocessException("Child returned %s" % code, code)
            return

        assert args[0].endswith("opensfm"), cmd
        folder = args[-1]
        submodel = re.search(r"(submodel_\d+)/opensfm$", folder)
        self.worked(args[1] + (":" + submodel.group(1) if submodel else ""))
        getattr(self, args[1])(folder)

    # OpenSfM commands

    def images(self, folder):
        return [os.path.basename(line) for line in read(os.path.join(folder, "image_list.txt")).split("\n") if line]

    def settings(self, folder):
        """What the features and the matches depend on"""
        lines = read(os.path.join(folder, "config.yaml")).split("\n")
        return "|".join(l for l in lines if re.match("feature_type|feature_process_size|matcher_type", l))

    def detect_features(self, folder):
        for image in self.images(folder):
            path = os.path.join(folder, "features", image + ".features")
            # OpenSfM skips an image whose file exists
            if not os.path.exists(path):
                self.write(path, "features " + digest(image, re.sub("matcher.*", "", self.settings(folder))))
        self.write(os.path.join(folder, "reports", "features.json"), "{}")

    def match_features(self, folder):
        for image in self.images(folder):
            features = read(os.path.join(folder, "features", image + ".features"))
            self.write(os.path.join(folder, "matches", image + ".matches"),
                       "matches " + digest(features, self.settings(folder)))
        self.write(os.path.join(folder, "reports", "matches.json"), "{}")

    def correct_rolling_shutter(self, folder):
        for image in self.images(folder):
            path = os.path.join(folder, "features", image + ".features")
            self.write(path, "corrected " + read(path))

    def create_tracks(self, folder):
        parts = []
        for image in self.images(folder):
            parts.append(read(os.path.join(folder, "matches", image + ".matches")))
        self.write(os.path.join(folder, "tracks.csv"), "tracks " + digest(*parts))

    def reconstruct(self, folder):
        self.write(os.path.join(folder, "reconstruction.json"), json.dumps([{
            "cameras": {"camera": {}}, "points": {},
            "shots": {image: {"camera": "camera", "rotation": [0.0, 0.0, 0.0], "gps_accuracy": [1],
                              "translation": [10.0 * i, 10.0 * (i % 2), 0.0]}
                      for i, image in enumerate(self.images(folder))},
            "made_of": "local " + digest(read(os.path.join(folder, "tracks.csv")))}]))

    def change(self, source, target, name):
        """Rewrite a reconstruction so that doing it twice is visible"""
        reconstruction = json.loads(read(source))
        reconstruction[0]["made_of"] = "%s(%s)" % (name, reconstruction[0]["made_of"])
        self.write(target, json.dumps(reconstruction))

    def compute_statistics(self, folder):
        self.write(os.path.join(folder, "stats", "stats.json"),
                   json.dumps({"made_of": digest(read(os.path.join(folder, "reconstruction.json")))}))

    def export_geocoords(self, folder):
        submodel = re.search(r"(submodel_\d+)/opensfm$", folder)
        self.worked("export_geocoords" + (":" + submodel.group(1) if submodel else ""))
        self.change(os.path.join(folder, "reconstruction.json"),
                    os.path.join(folder, "reconstruction.geocoords.json"), "geo")

    def export_visualsfm(self, folder):
        content = read(os.path.join(folder, "undistorted", "reconstruction.json"))
        images = ["images/%s.tif %s" % (i, digest(content)) for i in json.loads(content)[0]["shots"]]
        self.write(os.path.join(folder, "undistorted", "reconstruction.nvm"),
                   "NVM_V3\n\n%s\n%s\n" % (len(images), "\n".join(images)))

    def export_ply(self, folder):
        self.write(os.path.join(folder, "reconstruction.ply"),
                   "ply " + digest(read(os.path.join(folder, "undistorted", "reconstruction.json"))))

    def undistort(self, data, reconstruction, index, tracks, output, image_filter):
        folder = data.data_path
        self.worked("undistort")
        content = read(os.path.join(folder, reconstruction))
        for image in json.loads(content)[0]["shots"]:
            if data.image_files and image not in data.image_files:
                continue
            pixels = image_filter(image, image) if image_filter is not None else image
            self.write(os.path.join(folder, output, "images", image + ".tif"), digest(pixels, content))
        self.write(os.path.join(folder, output, "reconstruction.json"), content)
        self.write(os.path.join(folder, output, "tracks.csv"), read(os.path.join(folder, "tracks.csv")))

    def create_submodels(self, folder):
        images = self.images(folder)
        for i, group in enumerate([images[:3], images[1:]]):
            submodel = os.path.join(folder, "..", "submodels", "submodel_%04d" % i)
            os.makedirs(os.path.join(submodel, "images"))
            os.makedirs(os.path.join(submodel, "opensfm", "reports"))
            for image in group:
                os.symlink("../../../images/" + image, os.path.join(submodel, "images", image))
            self.write(os.path.join(submodel, "opensfm", "image_list.txt"),
                       "\n".join("../images/" + image for image in group))
            shutil.copyfile(os.path.join(folder, "config.yaml"), os.path.join(submodel, "opensfm", "config.yaml"))
            for name in ["camera_models.json", "reference_lla.json", "exif", "features", "matches"]:
                if os.path.exists(os.path.join(folder, name)):
                    os.symlink("../../../opensfm/" + name, os.path.join(submodel, "opensfm", name))

    def align(self, submodel_paths):
        self.worked("align")
        for path in submodel_paths:
            if os.path.isfile(os.path.join(path, "reconstruction.json")):
                self.change(os.path.join(path, "reconstruction.json"),
                            os.path.join(path, "reconstruction.aligned.json"), "aligned")

    # Later stages

    def filter_points(self, source, target, stats, **kwargs):
        submodel = re.search(r"submodel_\d+(?=/odm_filterpoints)", target)
        self.worked("odm_filterpoints" + (":" + submodel.group(0) if submodel else ""))
        self.write(target, "odm_filterpoints(%s)" % digest(read(source)))

    def later_stages(self):
        fakes = self

        def make(real, inputs, outputs):
            class Stage(real):
                def process(self, args, outputs_):
                    folder = args.project_path
                    if self.exists(folder) and not self.rerun():
                        return
                    submodel = re.search(r"submodel_\d+$", folder)
                    fakes.worked(self.name + (":" + submodel.group(0) if submodel else ""))
                    content = "%s(%s)" % (self.name, digest(*[read(os.path.join(folder, p)) for p in inputs(args)]))
                    self.write(folder, content)

                def exists(self, folder):
                    # The real stages check the first file they write too
                    return os.path.exists(os.path.join(folder, outputs[0]))

                def write(self, folder, content):
                    for p in outputs:
                        fakes.write(os.path.join(folder, p), content)
            return Stage

        cloud = "opensfm/undistorted/openmvs/scene_dense_dense_filtered.ply"
        filtered = "odm_filterpoints/point_cloud.ply"
        obj = "odm_texturing/odm_textured_model_geo.obj"
        laz = "odm_georeferencing/odm_georeferenced_model.laz"
        always = lambda *paths: lambda args: paths

        class Georeferencing(make(odm_app.ODMGeoreferencingStage, always(filtered),
                                  [laz, "odm_georeferencing/odm_georeferenced_model.bounds.gpkg"])):
            def write(self, folder, content):
                # The point cloud, and then the alignment of the textured model
                fakes.write(os.path.join(folder, laz), content)
                path = os.path.join(folder, obj)
                unaligned = path.replace(".obj", "_unaligned.obj")
                os.rename(path, unaligned)
                fakes.write(path, "aligned(%s)" % read(unaligned))
                fakes.write(os.path.join(folder, "odm_georeferencing", "odm_georeferenced_model.bounds.gpkg"), content)

                # The real stage crops to this boundary
                if self.boundary is not None:
                    fakes.write(os.path.join(folder, "odm_georeferencing", "odm_georeferenced_model.bounds.geojson"),
                                json.dumps(self.boundary))

            def process(self, args, outputs):
                self.boundary = outputs.get("boundary") if args.crop == 0 else None
                super().process(args, outputs)

        class Texturing(make(odm_app.ODMMvsTexStage,
                             always("odm_meshing/odm_mesh.ply", "opensfm/undistorted/reconstruction.nvm"), [obj])):
            def write(self, folder, content):
                # Like the real stage, take away the original of the model it replaces
                unaligned = os.path.join(folder, obj.replace(".obj", "_unaligned.obj"))
                if os.path.isfile(unaligned):
                    os.unlink(unaligned)
                super().write(folder, content)

        ortho = "odm_orthophoto/odm_orthophoto.tif"
        parts = ["odm_orthophoto/odm_orthophoto_feathered.tif", "odm_orthophoto/odm_orthophoto_cut.tif"]

        class Orthophoto(make(odm_app.ODMOrthoPhotoStage, always(obj, laz), [ortho])):
            def write(self, folder, content):
                super().write(folder, content)
                # What the merge of a split job is made from
                if osfm.is_submodel(os.path.join(folder, "opensfm")):
                    for path in parts:
                        fakes.write(os.path.join(folder, path), content)

        real_post_process = odm_app.ODMPostProcess

        class PostProcess(make(real_post_process, always("odm_orthophoto/odm_orthophoto.tif"),
                               ["3d_tiles/tileset.json"])):
            def process(self, args, outputs):
                super().process(args, outputs)
                # Copies the results for --copy-to
                real_post_process.process(self, args, outputs)

        class Merge(odm_app.ODMMergeStage):
            def process(self, args, outputs):
                if not outputs["large"]:
                    self.progress = 0.0
                    return
                target = os.path.join(args.project_path, "odm_orthophoto", "odm_orthophoto.tif")
                if not os.path.exists(target) or self.rerun():
                    fakes.worked("merge")
                    submodels = os.path.join(args.project_path, "submodels")
                    fakes.write(target, "merge " + digest(*[
                        read(path) for paths in osfm.get_all_submodel_paths(submodels, *parts) for path in paths]))
                self.next_stage = self.last_stage()

        return {
            "ODMMergeStage": Merge,
            "ODMOpenMVSStage": make(odm_app.ODMOpenMVSStage, always("opensfm/undistorted/reconstruction.json"),
                                    [cloud, "opensfm/undistorted/openmvs/scene_dense.mvs",
                                     "opensfm/undistorted/openmvs/depthmaps/depth0000.dmap"]),
            "ODMeshingStage": make(odm_app.ODMeshingStage, always(filtered),
                                   ["odm_meshing/odm_mesh.ply", "odm_meshing/odm_25dmesh.ply"]),
            "ODMMvsTexStage": Texturing,
            "ODMGeoreferencingStage": Georeferencing,
            "ODMDEMStage": make(odm_app.ODMDEMStage, always(laz), ["odm_dem/dsm.tif"]),
            "ODMOrthoPhotoStage": Orthophoto,
            "ODMReport": make(odm_app.ODMReport, always("odm_orthophoto/odm_orthophoto.tif"),
                              ["odm_report/shots.geojson"]),
            "ODMPostProcess": PostProcess,
        }
