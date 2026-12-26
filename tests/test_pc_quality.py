import argparse
import os
import tempfile
import types
import unittest

from modules import arghelpers
from modules import config
from modules.utils import get_depthmap_resolution


def photo(width, height):
    return types.SimpleNamespace(width=width, height=height)


class TestPCQuality(unittest.TestCase):
    def setUp(self):
        self._saved_args = config.args

    def tearDown(self):
        config.args = self._saved_args

    def _parse(self, extra_args=None):
        parser = argparse.ArgumentParser()
        argv = ['--project-path', '/datasets'] + (extra_args or [])
        return config.config(argv, parser=parser)

    def test_depthmap_resolution_table(self):
        table = [
            # (label, photos, expected_by_quality)
            (
                'below 6 MP, lower qualities clamped to 320',
                [photo(1000, 1000)],
                {'ultra-plus': 1000, 'ultra': 1000, 'high': 500, 'medium': 320, 'low': 320, 'lowest': 320},
            ),
            (
                'below 6 MP',
                [photo(2000, 1500)],
                {'ultra-plus': 2000, 'ultra': 2000, 'high': 1000, 'medium': 500, 'low': 320, 'lowest': 320},
            ),
            (
                'exactly 6 MP',
                [photo(3000, 2000)],
                {'ultra-plus': 1500, 'ultra': 1500, 'high': 750, 'medium': 375, 'low': 320, 'lowest': 320},
            ),
            (
                '20 MP',
                [photo(5472, 3648)],
                {'ultra-plus': 2736, 'ultra': 2736, 'high': 1368, 'medium': 684, 'low': 369, 'lowest': 320},
            ),
            (
                'exactly 42 MP',
                [photo(7000, 6000)],
                {'ultra-plus': 3500, 'ultra': 3500, 'high': 1750, 'medium': 875, 'low': 472, 'lowest': 320},
            ),
            (
                'just above 42 MP',
                [photo(7500, 5601)],
                {'ultra-plus': 3750, 'ultra': 1875, 'high': 937, 'medium': 468, 'low': 320, 'lowest': 320},
            ),
            (
                '45 MP',
                [photo(8192, 5460)],
                {'ultra-plus': 4096, 'ultra': 2048, 'high': 1024, 'medium': 512, 'low': 320, 'lowest': 320},
            ),
            (
                '45 MP portrait',
                [photo(5460, 8192)],
                {'ultra-plus': 4096, 'ultra': 2048, 'high': 1024, 'medium': 512, 'low': 320, 'lowest': 320},
            ),
            (
                'mixed 20 MP and 45 MP uses largest',
                [photo(5472, 3648), photo(8192, 5460)],
                {'ultra-plus': 4096, 'ultra': 2048, 'high': 1024, 'medium': 512, 'low': 320, 'lowest': 320},
            ),
            (
                'missing dimensions',
                [photo(None, None)],
                {'ultra-plus': 640, 'ultra': 640, 'high': 640, 'medium': 640, 'low': 640, 'lowest': 640},
            ),
        ]

        for label, photos, expected_by_quality in table:
            for quality, expected in expected_by_quality.items():
                with self.subTest(size=label, quality=quality):
                    args = self._parse(['--pc-quality', quality])
                    self.assertEqual(get_depthmap_resolution(args, photos), expected)

    def test_rerun_stage_between_ultra_and_ultra_plus(self):
        expected = config.processopts[config.processopts.index('opensfm'):]
        cases = [
            ('ultra', 'ultra-plus'),
            ('ultra-plus', 'ultra'),
            ('medium', 'ultra-plus'),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            opts_json = os.path.join(tmpdir, 'options.json')
            for old_quality, new_quality in cases:
                with self.subTest(old=old_quality, new=new_quality):
                    arghelpers.save_opts(opts_json, self._parse(['--pc-quality', old_quality]))
                    new_args = self._parse(['--pc-quality', new_quality])
                    rerun_from, diff = arghelpers.find_rerun_stage(
                        opts_json,
                        new_args,
                        config.rerun_stages,
                        config.processopts,
                    )
                    self.assertEqual(rerun_from, expected)
                    self.assertEqual(diff, {'pc_quality': old_quality})


if __name__ == '__main__':
    unittest.main()
