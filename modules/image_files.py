"""
Record of the image files that the results of a project were made from.

images.json lists only the images that could be read, and the engine puts
masks and video frames of its own into the images folder. So the dataset stage
saves the names and sizes of the files that the user put there. The next start
compares them with the folder to see if images came, went or were replaced.
"""
import json
import os
import re

from modules import context
from modules import log
from modules.journal import IMAGE_FILES as FILENAME, write_atomic

FRAMES_FILENAME = "frames.json"

# How many file names of each kind the log gives
NAMES_IN_LOG = 3


class Changes:
    """Names of the files that differ from the record. False if there are none."""

    def __init__(self, added=(), removed=(), replaced=()):
        self.added = sorted(added)
        self.removed = sorted(removed)
        self.replaced = sorted(replaced)

    def __bool__(self):
        return bool(self.added or self.removed or self.replaced)

    def __str__(self):
        parts = []
        for what in ["added", "removed", "replaced"]:
            names = getattr(self, what)
            if names:
                more = len(names) - NAMES_IN_LOG
                parts.append("%s %s (%s%s)" % (len(names), what, ", ".join(names[:NAMES_IN_LOG]),
                                               " and %s more" % more if more > 0 else ""))
        return ", ".join(parts)

    def has_video(self):
        return any(is_source(f, context.supported_video_extensions)
                   for f in self.added + self.removed + self.replaced)


def is_source(filename, extensions):
    """Is this a file with one of the extensions, and not a mask?"""
    name, ext = os.path.splitext(filename)
    return ext.lower() in extensions and name[-5:] != "_mask"


def file_size(path):
    """Size of a file in bytes, None if there is no such file"""
    return os.path.getsize(path) if os.path.isfile(path) else None


def listed_frames(images_dir):
    """The list in frames.json, None if the file is missing or is no list of plain file names"""
    try:
        with open(os.path.join(images_dir, FRAMES_FILENAME), encoding="utf-8") as f:
            frames = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(frames, list) and all(isinstance(f, str) and f and os.path.basename(f) == f for f in frames):
        return frames
    return None


def video_frames(images_dir):
    """
    Names of the frames that the engine extracted from the videos. Without a
    usable frames.json an extraction did not end, and the names tell.
    """
    frames = listed_frames(images_dir)
    if frames is not None:
        return frames
    entries = os.listdir(images_dir)
    videos = [re.escape(os.path.splitext(f)[0]) for f in entries
              if is_source(f, context.supported_video_extensions)]
    if not videos:
        return []
    frame = re.compile(r"(?:%s)_\d+_\d+\.jpg" % "|".join(videos))
    return [f for f in entries if frame.fullmatch(f)]


def scan(images_dir):
    """Size of every image and video that the user put in the folder, by name"""
    if not os.path.isdir(images_dir):
        return {}
    extensions = context.supported_extensions | context.supported_video_extensions
    frames = set(video_frames(images_dir))
    sizes = {f: file_size(os.path.join(images_dir, f)) for f in os.listdir(images_dir)
             if is_source(f, extensions) and f not in frames}
    return {f: size for f, size in sizes.items() if size is not None}


def load(project_path):
    """
    :return {"files": {name: size}, "masks": {name: size}}, where the masks are
        those that the engine made. None if the project has no record.
    """
    path = os.path.join(project_path, FILENAME)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except ValueError:
        log.WARNING("Cannot read %s, changed images will not be noticed in this run" % path)
        return None


def save(project_path, files, masks):
    write_atomic(os.path.join(project_path, FILENAME), json.dumps({"files": files, "masks": masks}))


def compare(record, files):
    """
    :param record what load() returned
    :param files what scan() returned
    :return Changes. There are none without a record, and none without files:
        a project may be kept without its images.
    """
    if record is None or not files:
        return Changes()
    old = record["files"]
    return Changes(added=set(files) - set(old), removed=set(old) - set(files),
                   replaced=[f for f in files if f in old and files[f] != old[f]])


def find_changes(project_path):
    """Compare the images folder of a project with its record"""
    return compare(load(project_path), scan(os.path.join(project_path, "images")))
