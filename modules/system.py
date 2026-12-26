import ctypes
import os
import errno
import json
import datetime
import re
import shlex
import sys
import subprocess
import string
import signal
import io
import shutil
from collections import deque

from modules import context
from modules import log

class SubprocessException(Exception):
    def __init__(self, msg, errorCode):
        super().__init__(msg)
        self.errorCode = errorCode

class ExitException(Exception):
    pass

def get_ccd_widths():
    """Return the CCD Width of the camera listed in the JSON defs file."""
    with open(context.ccd_widths_path) as f:
        sensor_data = json.loads(f.read())
    return dict(zip(map(string.lower, sensor_data.keys()), sensor_data.values()))

running_subprocesses = []
cleanup_callbacks = []

def add_cleanup_callback(func):
    global cleanup_callbacks
    cleanup_callbacks.append(func)

def remove_cleanup_callback(func):
    global cleanup_callbacks

    try:
        cleanup_callbacks.remove(func)
    except ValueError as e:
        log.EXCEPTION("Tried to remove %s from cleanup_callbacks but got: %s" % (str(func), str(e)))

def exit_gracefully():
    global running_subprocesses
    global cleanup_callbacks

    log.WARNING("Caught TERM/INT signal, attempting to exit gracefully...")

    for cb in cleanup_callbacks:
        cb()

    for sp in running_subprocesses:
        log.WARNING("Sending TERM signal to PID %s..." % sp.pid)
        if sys.platform == 'win32':
            os.kill(sp.pid, signal.CTRL_C_EVENT)
        else:
            os.killpg(os.getpgid(sp.pid), signal.SIGTERM)
    
    os._exit(1)

def sighandler(signum, frame):
    exit_gracefully()

signal.signal(signal.SIGINT, sighandler)
signal.signal(signal.SIGTERM, sighandler)

def run(cmd, env_paths=[context.superbuild_bin_path], env_vars={}, packages_paths=context.python_packages_paths, quiet=False, stdout=None, cwd=None):
    """
    Run a system command
    :param cmd a list starts the program with each item as one argument, exactly as given and with no shell.
        Use a list for a command that holds a text of the user, such as a file name or the value of an option.
        A string goes through the shell.
    :param stdout open file that takes the standard output of the program. The log then gets only its errors.
    :param cwd directory in which to run the command. Defaults to the current directory.
    """
    global running_subprocesses

    shell = isinstance(cmd, str)
    if not shell:
        args = [str(arg) for arg in cmd]
        cmd = shlex.join(args) # For the log

    if not quiet:
        log.INFO('running %s' % cmd)
    env = os.environ.copy()

    sep = ":"
    if sys.platform == 'win32':
        sep = ";"

    if len(env_paths) > 0:
        env["PATH"] = env["PATH"] + sep + sep.join(env_paths)
    
    if len(packages_paths) > 0:
        env["PYTHONPATH"] = env.get("PYTHONPATH", "") + sep + sep.join(packages_paths) 
    if shell and sys.platform == 'darwin':
        # Propagate DYLD_LIBRARY_PATH
        cmd = "export DYLD_LIBRARY_PATH=\"%s\" && %s" % (env.get("DYLD_LIBRARY_PATH", ""), cmd)

    for k in env_vars:
        env[k] = str(env_vars[k])

    if not shell and sys.platform == 'win32':
        # Without a shell, Windows looks for the program in the PATH of this process, not in env
        args[0] = shutil.which(args[0], path=env["PATH"]) or args[0]

    if stdout is None:
        outputs = {'stdout': subprocess.PIPE, 'stderr': subprocess.STDOUT}
    else:
        outputs = {'stdout': stdout, 'stderr': subprocess.PIPE}

    try:
        p = subprocess.Popen(cmd if shell else args, shell=shell, env=env, cwd=cwd, start_new_session=True, **outputs)
    except FileNotFoundError as e:
        # The code a shell gives for a missing program
        raise SubprocessException(str(e), 127)

    running_subprocesses.append(p)
    lines = deque()
    for line in io.TextIOWrapper(p.stdout if stdout is None else p.stderr):
        print(line, end="")

        lines.append(line.strip())
        if len(lines) == 11:
            lines.popleft()

    retcode = p.wait()
    if not shell and retcode < 0:
        # The code a shell gives for a program that a signal ended. Callers test for it, such as 137 for out of memory.
        retcode = 128 - retcode

    if not quiet:
        log.logger.log_json_process(cmd, retcode, list(lines))

    running_subprocesses.remove(p)
    if retcode < 0:
        raise SubprocessException("Child was terminated by signal {}".format(-retcode), -retcode)
    elif retcode > 0:
        raise SubprocessException("Child returned {}".format(retcode), retcode)


def find_unsafe_shell_char(path):
    """
    Return a character in path that the shell would change inside double
    quotes, or None if the shell keeps path as given.
    """
    if sys.platform == 'win32':
        if '"' in path:
            return '"'
        if re.search(r'%[^%]+%', path):
            return '%'
        return None

    for ch in ('$', '`', '"', '\\'):
        if ch in path:
            return ch
    return None


def compiled_tools_can_open(path):
    """
    Return False if the C++ code of OpenSfM, OpenMVS and texrecon cannot open
    path. It opens files with the code page of the Windows system but gets
    their paths in UTF-8, so it loses a letter outside ASCII unless that code
    page is UTF-8 (65001).
    """
    if sys.platform != 'win32' or path.isascii():
        return True
    return ctypes.windll.kernel32.GetACP() == 65001


def check_project_path(path):
    """
    Raise ExitException if the shell would change the absolute path of a
    project folder inside double quotes, or if OpenSfM cannot open that path.
    """
    full_path = os.path.abspath(path)
    ch = find_unsafe_shell_char(full_path)
    if ch is not None:
        raise ExitException(
            "Cannot use project path %s: it holds '%s', which the shell changes. "
            "Move or rename the project folder and try again." % (full_path, ch)
        )
    if not compiled_tools_can_open(full_path):
        raise ExitException(
            "Cannot use project path %s: it holds '%s', and OpenSfM opens only plain letters in a path on this Windows system. "
            "Use a project folder whose whole path has only plain letters (a to z, no accents), digits and "
            "common signs, and try again."
            % (full_path, next(c for c in full_path if not c.isascii()))
        )


def run_submodel(argv):
    """
    Start the engine again to process a submodel
    :param argv result of get_submodel_argv
    """
    argv = list(argv)
    if sys.platform == 'win32':
        # argv[0] is run.bat without its extension. Windows starts a batch file through cmd.exe,
        # so start run.py the way run.bat does. This process already has the environment of run.bat.
        argv = [sys.executable, "-X", "utf8", argv[0] + ".py"] + argv[1:]

    run(argv, env_vars=os.environ.copy())


def now():
    """Return the current time"""
    return datetime.datetime.now().strftime('%a %b %d %H:%M:%S %Z %Y')


def now_raw():
    return datetime.datetime.now()


def benchmark(start, benchmarking_file, process):
    """
    runs a benchmark with a start datetime object
    :return: the running time (delta)
    """
    # Write to benchmark file
    delta = (datetime.datetime.now() - start).total_seconds()
    with open(benchmarking_file, 'a') as b:
        b.write('%s runtime: %s seconds\n' % (process, delta))

def mkdir_p(path):
    """Make a directory including parent directories.
    """
    try:
        os.makedirs(path)
    except os.error as exc:
        if exc.errno != errno.EEXIST or not os.path.isdir(path):
            raise

# Python2 shutil.which
def which(program):
    path=os.getenv('PATH')
    for p in path.split(os.path.pathsep):
        p=os.path.join(p,program)
        if os.path.exists(p) and os.access(p,os.X_OK):
            return p

def link_file(src, dst):
    if os.path.isdir(dst):
        dst = os.path.join(dst, os.path.basename(src))

    if not os.path.isfile(dst):
        if sys.platform == 'win32':
            os.link(src, dst)
        else:
            os.symlink(os.path.relpath(os.path.abspath(src), os.path.dirname(os.path.abspath(dst))), dst)

def move_files(src, dst):
    if not os.path.isdir(dst):
        raise IOError("Not a directory: %s" % dst)

    for f in os.listdir(src):
        if os.path.isfile(os.path.join(src, f)):
            shutil.move(os.path.join(src, f), dst)

def delete_files(folder, exclude=()):
    if not os.path.isdir(folder):
        return

    for f in os.listdir(folder):
        if os.path.isfile(os.path.join(folder, f)):
            if not exclude or not f.endswith(exclude):
                os.unlink(os.path.join(folder, f))
