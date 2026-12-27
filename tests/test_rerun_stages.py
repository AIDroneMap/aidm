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

    def _parse(self, extra_args=None, project_path='/datasets'):
        parser = argparse.ArgumentParser()
        argv = ['--project-path', project_path] + (extra_args or [])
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
            'force_gps': 'dataset',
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

    def test_find_rerun_stage_for_split_and_image_groups(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            opts_json = os.path.join(tmpdir, 'options.json')
            plain_project = os.path.join(tmpdir, 'plain')
            groups_project = os.path.join(tmpdir, 'with_groups')
            os.makedirs(plain_project)
            os.makedirs(groups_project)

            project_groups_file = os.path.join(groups_project, 'image_groups.txt')
            with open(project_groups_file, 'w', encoding='utf-8') as f:
                f.write('img_0.jpg group_0\n')

            external_groups_file = os.path.join(tmpdir, 'groups.txt')
            with open(external_groups_file, 'w', encoding='utf-8') as f:
                f.write('img_0.jpg group_0\n')

            from_dataset = config.processopts[config.processopts.index('dataset'):]
            # --dtm enables --pc-classify, which is read at odm_georeferencing
            from_georef = config.processopts[config.processopts.index('odm_georeferencing'):]
            from_opensfm = config.processopts[config.processopts.index('opensfm'):]

            cases = [
                (
                    'split option with changed dtm',
                    plain_project,
                    ['--split', '100'],
                    ['--split', '100', '--dtm'],
                    from_dataset,
                ),
                (
                    'split-image-groups option with changed dtm',
                    plain_project,
                    ['--split-image-groups', external_groups_file],
                    ['--split-image-groups', external_groups_file, '--dtm'],
                    from_dataset,
                ),
                (
                    'split-image-groups option with changed feature quality',
                    plain_project,
                    ['--split-image-groups', external_groups_file],
                    ['--split-image-groups', external_groups_file, '--feature-quality', 'medium'],
                    from_dataset,
                ),
                (
                    'project image_groups.txt with changed dtm',
                    groups_project,
                    [],
                    ['--dtm'],
                    from_dataset,
                ),
                (
                    'project image_groups.txt with changed feature quality',
                    groups_project,
                    [],
                    ['--feature-quality', 'medium'],
                    from_dataset,
                ),
                (
                    'unsplit project with changed dtm',
                    plain_project,
                    [],
                    ['--dtm'],
                    from_georef,
                ),
                (
                    'unsplit project with changed feature quality',
                    plain_project,
                    [],
                    ['--feature-quality', 'medium'],
                    from_opensfm,
                ),
                (
                    'unchanged split-image-groups option',
                    plain_project,
                    ['--split-image-groups', external_groups_file],
                    ['--split-image-groups', external_groups_file],
                    None,
                ),
                (
                    'unchanged project image_groups.txt',
                    groups_project,
                    [],
                    [],
                    None,
                ),
            ]

            for label, project_path, base_extra, new_extra, expected in cases:
                with self.subTest(case=label, source='options.json'):
                    _, base_args = self._parse(base_extra, project_path=project_path)
                    arghelpers.save_opts(opts_json, base_args)
                    _, new_args = self._parse(new_extra, project_path=project_path)

                    rerun_from, diff = arghelpers.find_rerun_stage(
                        opts_json,
                        new_args,
                        config.rerun_stages,
                        config.processopts,
                    )
                    self.assertEqual(rerun_from, expected)
                    if expected is None:
                        self.assertEqual(diff, {})
                    else:
                        self.assertTrue(diff)

            # Previous options from the journal after a stopped run
            for label, project_path, base_extra, new_extra in [
                (
                    'journal prev_args with split-image-groups option',
                    plain_project,
                    ['--split-image-groups', external_groups_file],
                    ['--split-image-groups', external_groups_file, '--dtm'],
                ),
                (
                    'journal prev_args with project image_groups.txt',
                    groups_project,
                    [],
                    ['--dtm'],
                ),
            ]:
                with self.subTest(case=label):
                    missing_opts = os.path.join(tmpdir, 'missing.json')
                    _, base_args = self._parse(base_extra, project_path=project_path)
                    _, new_args = self._parse(new_extra, project_path=project_path)

                    rerun_from, diff = arghelpers.find_rerun_stage(
                        missing_opts,
                        new_args,
                        config.rerun_stages,
                        config.processopts,
                        prev_args=arghelpers.args_to_dict(base_args),
                    )
                    self.assertEqual(rerun_from, from_dataset)
                    self.assertTrue(diff)


if __name__ == '__main__':
    unittest.main()
