import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
PATCH = ROOT / "docker" / "patch_fpcfilter.py"

# The spacing estimate of FPCFilter at commit 5c188e12, the commit
# SuperBuild/cmake/External-FPCFilter.cmake pins, without the lines between.
SOURCE = """\
            size_t np = file.points.size();
            size_t SAMPLES = std::min<size_t>(np, 10000);

            std::unordered_map<uint64_t, size_t> dist_map;

            std::random_device rd;
            std::mt19937_64 gen(rd());
            std::uniform_int_distribution<size_t> randomDis(
                0, np - 1
            );

                #pragma omp for
                for (long long i = 0; i < SAMPLES; ++i)
                {
                    const size_t idx = randomDis(gen);
                    knnSearch(file.points[idx], count, indices, sqr_dists);
"""


class TestFPCFilterPatch(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="fpcfilter patch ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "fastoutlierfilter.hpp"

    def patch(self):
        return subprocess.run([sys.executable, str(PATCH), str(self.root)],
                              capture_output=True, text=True)

    def test_no_random_sample_is_left_with_either_line_ending(self):
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline):
                self.source.write_bytes(SOURCE.replace("\n", newline).encode())

                result = self.patch()

                self.assertEqual(result.returncode, 0, result.stderr)
                patched = self.source.read_bytes().decode()
                self.assertNotIn("random", patched)
                self.assertNotIn("gen", patched)
                self.assertIn("std::map<uint64_t, size_t> dist_map;" + newline, patched)
                self.assertIn("const size_t idx = i * np / SAMPLES;" + newline, patched)
                self.assertEqual(patched.count("\n"), patched.count(newline))

    def test_repeated_patch_changes_nothing(self):
        self.source.write_bytes(SOURCE.encode())
        self.assertEqual(self.patch().returncode, 0)
        patched = self.source.read_bytes()

        result = self.patch()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.source.read_bytes(), patched)

    def test_changed_source_stops_the_build_and_writes_nothing(self):
        for before, after in (("std::unordered_map", "std::map"),
                              ("gen(rd())", "gen(42)"),
                              ("idx = randomDis(gen)", "idx = i"),
                              (SOURCE, SOURCE + SOURCE)):
            with self.subTest(before=before, after=after):
                changed = SOURCE.replace(before, after).encode()
                self.source.write_bytes(changed)

                result = self.patch()

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("FPCFilter source changed", result.stderr)
                self.assertEqual(self.source.read_bytes(), changed)


if __name__ == "__main__":
    unittest.main()
