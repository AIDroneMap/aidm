import argparse
import os
import tempfile
import unittest

from modules import config
from modules import arghelpers


class TestRerunStages(unittest.TestCase):
    def setUp(self):
        self._saved_args = config.args

    def tearDown(self):
        config.args = self._saved_args

    def _parse(self, extra_args=None):
        parser = argparse.ArgumentParser()
        argv = ['--project-path', '/datasets'] + (extra_args or [])
        args = config.config(argv, parser=parser)
        return parser, args

    def test_every_parser_option_has_valid_rerun_stage(self):
        parser, _ = self._parse()
        parser_dests = {action.dest for action in parser._actions}

        missing = sorted(parser_dests - set(config.rerun_stages))
        extra = sorted(set(config.rerun_stages) - parser_dests)
        invalid = {
            opt: stage
            for opt, stage in config.rerun_stages.items()
            if stage is not None and stage not in config.processopts
        }

        self.assertEqual(missing, [], 'Parser options missing from rerun_stages')
        self.assertEqual(extra, [], 'rerun_stages entries not in parser')
        self.assertEqual(invalid, {}, 'rerun_stages entries naming unknown stages')

    def test_fixed_options_map_to_reading_stage(self):
        expected = {
            'merge': 'merge',
            'smrf_scalar': 'odm_georeferencing',
            'smrf_slope': 'odm_georeferencing',
            'smrf_threshold': 'odm_georeferencing',
            'smrf_window': 'odm_georeferencing',
            'no_gpu': 'opensfm',
            'report_units': 'opensfm',
        }
        for opt, stage in expected.items():
            with self.subTest(option=opt):
                self.assertEqual(config.rerun_stages.get(opt), stage)

    def test_find_rerun_stage_for_changed_options(self):
        cases = [
            (['--merge', 'dem'], 'merge'),
            (['--smrf-scalar', '2.0'], 'odm_georeferencing'),
            (['--smrf-slope', '0.25'], 'odm_georeferencing'),
            (['--smrf-threshold', '1.0'], 'odm_georeferencing'),
            (['--smrf-window', '24.0'], 'odm_georeferencing'),
            (['--no-gpu'], 'opensfm'),
            (['--report-units', 'ft'], 'opensfm'),
            (['--merge', 'dem', '--split-overlap', '200'], 'split'),
            (['--merge', 'dem', '--gltf'], 'merge'),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            opts_json = os.path.join(tmpdir, 'options.json')
            _, base_args = self._parse()
            arghelpers.save_opts(opts_json, base_args)

            for extra_args, expected_stage in cases:
                with self.subTest(args=extra_args):
                    _, new_args = self._parse(extra_args)
                    rerun_from, diff = arghelpers.find_rerun_stage(
                        opts_json,
                        new_args,
                        config.rerun_stages,
                        config.processopts,
                    )
                    expected_stages = config.processopts[
                        config.processopts.index(expected_stage):
                    ]
                    self.assertEqual(rerun_from, expected_stages)
                    self.assertTrue(diff)


if __name__ == '__main__':
    unittest.main()
