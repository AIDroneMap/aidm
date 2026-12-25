"""
Journal of a run that has not ended well yet.

The stages decide what to do by the files they find. A stage that was
stopped halfway leaves files too, so the journal records which stage is
running, which ones finished and the options of the run. The next start reads
it, deletes what was left unfinished, and the files tell the truth again.
A run that ends well deletes its journal.
"""
import glob
import hashlib
import json
import os
import shutil
import threading
import time

from modules import log
from modules.arghelpers import args_to_dict

FILENAME = "unfinished_run.json"

# Record of the image files, see modules/image_files.py
IMAGE_FILES = "image_files.json"

# Files that every start writes, also one that changes no result
VOLATILE = {FILENAME, FILENAME + ".tmp", IMAGE_FILES, IMAGE_FILES + ".tmp",
            "log.json", "benchmark.txt",
            os.path.join("odm_georeferencing", "proj.txt")}


def sync():
    """Send written files to the disk, so that they outlive the machine"""
    if hasattr(os, "sync"):
        os.sync()


def write_atomic(path, data):
    """Write bytes or text so that path holds all of it or is not touched"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def remove(path):
    """Delete a file, a folder or a link, never what the link points to"""
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def remove_all(root, patterns):
    """Delete everything below root that matches one of the glob patterns"""
    for pattern in patterns:
        for path in glob.glob(os.path.join(glob.escape(root), pattern)):
            remove(path)


def exists_any(root, patterns):
    """Does anything below root match one of the glob patterns?"""
    return any(glob.glob(os.path.join(glob.escape(root), pattern)) for pattern in patterns)


def fingerprint(root):
    """Hash of the name, size and time of every file of a project"""
    entries = []
    for folder, _, files in os.walk(root):
        for name in files:
            path = os.path.join(folder, name)
            relpath = os.path.relpath(path, root)
            if relpath not in VOLATILE:
                stat = os.lstat(path)
                entries.append((relpath, stat.st_size, stat.st_mtime_ns))
    return hashlib.sha256(json.dumps(sorted(entries)).encode("utf-8")).hexdigest()


class RunJournal:
    """
    :param project_path folder of the project
    :param stages names of all the stages, in processing order
    """
    def __init__(self, project_path, stages):
        self.project_path = project_path
        self.stages = stages
        self.path = os.path.join(project_path, FILENAME)
        self.lock = threading.RLock()
        self.previous = self._load()
        self.state = self.previous or self._empty()

        # True if this run replaces results of an earlier one, because that
        # one was stopped or because the options ask for it
        self.discards = False

        # Seconds that earlier starts spent on what this run keeps, by stage
        self.earlier_seconds = {}
        self.began = None

    def _empty(self):
        return {
            "options": None,     # options of the run, as given
            "before": None,      # fingerprint of a finished project, before the run
            "finished": [],      # stages whose results are complete
            "rerun": [],         # stages that the options of the run ask to run again
            "stale": [],         # stages whose results have to be deleted
            "stage": None,       # stage that is running
            "steps_of": None,    # stage that the finished steps belong to
            "steps": [],
            "split_input": None, # what a split job put in the opensfm folder
            "seconds": {},       # time that the finished stages and steps took, by stage
        }

    def _load(self):
        if not os.path.isfile(self.path):
            return None
        try:
            with open(self.path, encoding="utf-8") as f:
                state = dict(self._empty(), **json.load(f))
        except ValueError:
            log.WARNING("Cannot read %s, all stages will run again" % self.path)
            return dict(self._empty(), stage=self.stages[0])

        # A run that was stopped before it changed a file left nothing behind
        if state["before"] is not None and state["before"] == fingerprint(self.project_path):
            return None
        return state

    def _save(self):
        write_atomic(self.path, json.dumps(self.state))

    def _from(self, stage):
        return self.stages[self.stages.index(stage):]

    def _ordered(self, names):
        return [s for s in self.stages if s in names]

    @property
    def options(self):
        """Options of the run that did not end, None if there is none"""
        return self.previous["options"] if self.previous else None

    @property
    def stale(self):
        return self.state["stale"]

    @property
    def split_input(self):
        return self.state["split_input"]

    def start(self, args, rerun=(), stale=(), split_input=None):
        """
        Record the start of a run and work out what the last one left behind.
        :param rerun stages that the options ask to run again
        :param stale stages whose results have to be deleted, on top of those
            that the last run left unfinished
        :param split_input what a split job put in the opensfm folder, None
            if the project is not a submodel
        """
        options = args_to_dict(args)
        state = self._empty()
        stale = set(stale)

        if self.previous:
            stopped = self.previous["stage"]
            stale |= set(self.previous["stale"]) | set(self.previous["rerun"])
            if stopped is not None:
                # The same --rerun again: the stages after it are not part of it
                if stopped == options["rerun"] == (self.previous["options"] or {}).get("rerun"):
                    stale.add(stopped)
                else:
                    stale |= set(self._from(stopped))

            owner = self.previous["steps_of"]
            if owner is not None and owner not in rerun and (not stale or self._ordered(stale)[0] == owner):
                state["steps_of"] = owner
                state["steps"] = self.previous["steps"]
            state["finished"] = [s for s in self.previous["finished"] if s not in stale and s not in rerun]
            state["seconds"] = {s: t for s, t in self.previous["seconds"].items()
                                if s in state["finished"] or (s == state["steps_of"] and state["steps"])}
            split_input = self.previous["split_input"]
        elif os.path.isfile(os.path.join(self.project_path, "options.json")):
            state["before"] = fingerprint(self.project_path)

        self.discards = self.previous is not None or bool(stale)
        state["options"] = options
        state["rerun"] = self._ordered(rerun)
        state["stale"] = self._ordered(stale)
        # A rerun of opensfm deletes its folder with all that is in it
        state["split_input"] = None if "opensfm" in rerun else split_input
        self.state = state
        self.earlier_seconds = dict(state["seconds"])
        self._save()

    def run_again(self, stages, stale=()):
        """
        Record more stages that run again, and more stages whose results have
        to be deleted, before discarded()
        """
        self.discards = self.discards or bool(stale)
        self.state["rerun"] = self._ordered(set(self.state["rerun"]) | set(stages))
        self.state["stale"] = self._ordered(set(self.state["stale"]) | set(stale))
        for stage in [*stages, *stale]:
            if stage in self.state["finished"]:
                self.state["finished"].remove(stage)
            self.state["seconds"].pop(stage, None)
            self.earlier_seconds.pop(stage, None)
        self._save()

    def take_as_finished(self, stages):
        """Record stages that an earlier run finished, for a project without a journal"""
        self.state["finished"] = self._ordered(set(self.state["finished"]) | set(stages))
        self._save()

    def invalidate(self, split_input):
        """Record that no result in this project may be used"""
        self.state = dict(self._empty(), stale=list(self.stages),
                          split_input=self.split_input or split_input)
        self._save()

    def discarded(self):
        """Record that the results of the stale stages are deleted"""
        self.state["stale"] = []
        sync()
        self._save()

    def begin(self, stage, has_steps=False):
        with self.lock:
            self.state["stage"] = stage
            if stage in self.state["finished"]:
                self.state["finished"].remove(stage)
            if has_steps and self.state["steps_of"] != stage:
                self.state["steps_of"] = stage
                self.state["steps"] = []
            self.began = time.monotonic()
            self._save()

    def _count_time(self, stage):
        self.state["seconds"][stage] = self.earlier_seconds.get(stage, 0) + time.monotonic() - self.began

    def finish(self, stage):
        with self.lock:
            sync()
            self._count_time(stage)
            self.state["stage"] = None
            if stage not in self.state["finished"]:
                self.state["finished"].append(stage)
            if stage in self.state["rerun"]:
                self.state["rerun"].remove(stage)
            if self.state["steps_of"] == stage:
                self.state["steps_of"] = None
                self.state["steps"] = []
            self._save()

    def is_finished(self, stage):
        return stage in self.state["finished"]

    def finish_step(self, *steps):
        """Record steps of the running stage that need not run again"""
        with self.lock:
            sync()
            self.state["steps"] += [s for s in steps if s not in self.state["steps"]]
            self._count_time(self.state["steps_of"])
            self._save()

    def keep_steps(self, keep):
        """Forget the finished steps for which keep(step) is false"""
        with self.lock:
            self.state["steps"] = [s for s in self.state["steps"] if keep(s)]
            self._save()

    def has_step(self, step):
        return step in self.state["steps"]

    def close(self):
        """Delete the journal: the run ended well"""
        sync()
        remove(self.path)
        remove(self.path + ".tmp")
