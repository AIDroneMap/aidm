import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from modules.dem import pdal


class TestRunPdalTranslateSmrf(unittest.TestCase):
    def run_with_stub_pdal(self, fin, fout):
        with tempfile.TemporaryDirectory() as tmp_dir:
            bin_dir = os.path.join(tmp_dir, "bin")
            os.mkdir(bin_dir)
            argv_file = os.path.join(tmp_dir, "argv.json")
            script = os.path.join(tmp_dir, "pdal_stub.py")

            with open(script, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys\n"
                    "with open(os.environ['PDAL_ARGV_OUT'], 'w', encoding='utf-8') as out:\n"
                    "    json.dump(sys.argv[1:], out)\n"
                )

            if sys.platform == "win32":
                with open(os.path.join(bin_dir, "pdal.cmd"), "w", encoding="utf-8") as f:
                    f.write('@"%s" "%s" %%*\n' % (sys.executable, script))
            else:
                stub = os.path.join(bin_dir, "pdal")
                os.replace(script, stub)
                os.chmod(stub, 0o755)

            env = {
                "PATH": bin_dir + os.pathsep + os.environ.get("PATH", ""),
                "PDAL_ARGV_OUT": argv_file,
            }
            with mock.patch.dict(os.environ, env):
                pdal.run_pdaltranslate_smrf(fin, fout, 1.25, 0.15, 0.5, 18.0)

            with open(argv_file, "r", encoding="utf-8") as f:
                return json.load(f)

    def test_quotes_paths_with_spaces(self):
        fin = "/data/my project/input cloud.laz"
        fout = "/data/my project/output cloud.laz"

        args = self.run_with_stub_pdal(fin, fout)

        self.assertEqual(args, [
            "translate",
            "-i", fin,
            "-o", fout,
            "smrf",
            "--overwrite",
            "--filters.smrf.scalar=1.25",
            "--filters.smrf.slope=0.15",
            "--filters.smrf.threshold=0.5",
            "--filters.smrf.window=18.0",
            "--writers.las.forward=scale,offset,vlr",
        ])

    @unittest.skipIf(sys.platform == "win32", "Windows paths cannot contain double quotes")
    def test_escapes_double_quotes_in_paths(self):
        fin = '/data/my "project"/input.laz'
        fout = '/data/my "project"/output.laz'

        args = self.run_with_stub_pdal(fin, fout)

        self.assertEqual(args[:5], [
            "translate",
            "-i", fin,
            "-o", fout,
        ])

    def test_keeps_plain_paths_working(self):
        fin = "/data/project/input.laz"
        fout = "/data/project/output.laz"

        args = self.run_with_stub_pdal(fin, fout)

        self.assertEqual(args[:5], [
            "translate",
            "-i", fin,
            "-o", fout,
        ])


if __name__ == "__main__":
    unittest.main()
