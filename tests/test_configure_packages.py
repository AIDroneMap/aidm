# Runs configure.sh from outside with a fake package manager, and checks that
# a refused package install is tried again and that a lasting one stops it.
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Logs its arguments. An install of the package MARKER fails for the first
# FAILURES attempts, every other call succeeds.
APT_GET = """#!/bin/bash
echo "apt-get $*" >> "$CALLS"
if [ "$1" = install ] && [[ " $* " == *" $MARKER "* ]]; then
    echo x >> "$CALLS.attempts"
    if [ "$(wc -l < "$CALLS.attempts")" -le "$FAILURES" ]; then
        echo "E: Failed to fetch http://example.com/pool/$MARKER.deb  404  Not Found" >&2
        exit 100
    fi
fi
"""


class TestConfigurePackages(unittest.TestCase):
    def run_configure(self, marker, failures, *args):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        fakes = {
            "apt-get": APT_GET,
            "sudo": '#!/bin/bash\nexec "$@"\n',
            "lsb_release": '#!/bin/bash\necho "Release: 24.04"\n',
            "sleep": '#!/bin/bash\necho "sleep $*" >> "$CALLS"\n',
        }
        for name in ("pip", "pip3", "pkg-config"):
            fakes[name] = f'#!/bin/bash\necho "{name} $*" >> "$CALLS"\n'
        bin_dir = work / "bin"
        bin_dir.mkdir()
        for name, text in fakes.items():
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        calls = work / "calls"
        env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", CALLS=str(calls),
                   MARKER=marker, FAILURES=str(failures))
        env.pop("GPU_REQUIREMENTS", None)
        result = subprocess.run(["bash", str(ROOT / "configure.sh"), *args], cwd=work, env=env,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=60)
        return result, calls.read_text().splitlines()

    # The command, a package only that install names, the name of the step.
    STEPS = (
        (("installruntimedeps",), "libspqr4", "runtime dependencies"),
        (("installreqs",), "libcgal-dev", "build dependencies"),
        (("installruntimedeps",), "tzdata", "tzdata package"),
        (("installpackages", "GPU image packages", "ffmpeg", "libtbbmalloc2"),
         "ffmpeg", "GPU image packages"),
    )

    def test_install_that_fails_twice_refreshes_the_index_and_succeeds(self):
        for args, marker, step in self.STEPS:
            with self.subTest(step=step):
                result, calls = self.run_configure(marker, 2, *args)
                self.assertEqual(result.returncode, 0, result.stdout)
                installs = [i for i, call in enumerate(calls)
                            if call.startswith("apt-get install") and marker in call.split()]
                self.assertGreaterEqual(len(installs), 3)
                first, second, third = installs[:3]
                self.assertEqual(calls[first], calls[third])
                self.assertEqual(calls[first + 1:second], ["sleep 30", "apt-get update"])
                self.assertEqual(calls[second + 1:third], ["sleep 30", "apt-get update"])

    def test_install_that_always_fails_stops_and_names_the_step(self):
        for args, marker, step in self.STEPS:
            with self.subTest(step=step):
                result, calls = self.run_configure(marker, 1000, *args)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"ERROR: cannot install the {step}", result.stdout)
                # Nothing runs after the last attempt.
                self.assertTrue(calls[-1].startswith("apt-get install"), calls[-1])
                self.assertIn(marker, calls[-1].split())


if __name__ == "__main__":
    unittest.main()
