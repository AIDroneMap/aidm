import shlex
import unittest
from unittest import mock

from modules.dem import pdal


class TestRunPdalTranslateSmrf(unittest.TestCase):
    def run_and_split(self, fin, fout):
        with mock.patch.object(pdal.system, "run") as run:
            pdal.run_pdaltranslate_smrf(fin, fout, 1.25, 0.15, 0.5, 18.0)

        run.assert_called_once()
        cmd = run.call_args[0][0]
        return shlex.split(cmd)

    def test_quotes_paths_with_spaces(self):
        fin = "/data/my project/input cloud.laz"
        fout = "/data/my project/output cloud.laz"

        tokens = self.run_and_split(fin, fout)

        self.assertEqual(tokens, [
            "pdal",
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

    def test_escapes_double_quotes_in_paths(self):
        fin = '/data/my "project"/input.laz'
        fout = '/data/my "project"/output.laz'

        tokens = self.run_and_split(fin, fout)

        self.assertEqual(tokens[:6], [
            "pdal",
            "translate",
            "-i", fin,
            "-o", fout,
        ])

    def test_keeps_plain_paths_working(self):
        fin = "/data/project/input.laz"
        fout = "/data/project/output.laz"

        tokens = self.run_and_split(fin, fout)

        self.assertEqual(tokens[:6], [
            "pdal",
            "translate",
            "-i", fin,
            "-o", fout,
        ])


if __name__ == "__main__":
    unittest.main()
