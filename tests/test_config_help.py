import contextlib
import io
import re
import unittest

from modules import config

EXPECTED_SENTENCE = (
    "If any image is above 42 megapixels, the engine halves the target "
    "resolution of the chosen quality for all images before applying size limits."
)
EXPECTED_ULTRA_PLUS_SENTENCE = (
    "With ultra-plus, the engine skips that halving, doubling the nominal "
    "target resolution and giving four times the nominal target pixel count "
    "of ultra before GSD sizing and downsampling rounding."
)
EXPECTED_HEIGHT_SENTENCE = (
    "The heights (geo_z) are read as meters, also when the coordinate system "
    "is in feet, so give them in meters."
)


def option_help(help_text, option):
    match = re.search(
        rf"(?m)^  {re.escape(option)}\b.*?(?=^  -|\Z)",
        help_text,
        re.DOTALL,
    )
    if match is None:
        return ""
    return " ".join(match.group(0).split())


class TestConfigHelp(unittest.TestCase):
    def test_quality_help_mentions_42_megapixel_limit(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            config.config(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = out.getvalue()

        feature_section = option_help(help_text, "--feature-quality")
        self.assertIn(EXPECTED_SENTENCE, feature_section, "--feature-quality")
        self.assertIn(f"{EXPECTED_SENTENCE} Can be one of:", feature_section, "--feature-quality")

        pc_section = option_help(help_text, "--pc-quality")
        self.assertIn(EXPECTED_SENTENCE, pc_section, "--pc-quality")
        self.assertIn(
            f"{EXPECTED_SENTENCE} {EXPECTED_ULTRA_PLUS_SENTENCE} Can be one of:",
            pc_section,
            "--pc-quality",
        )
        self.assertIn("ultra-plus", pc_section, "--pc-quality")
        self.assertIn("Default: medium", pc_section, "--pc-quality")

    def test_gcp_and_geo_help_name_the_unit_of_the_heights(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            config.config(["--help"])
        for option in ("--gcp", "--geo"):
            self.assertIn(EXPECTED_HEIGHT_SENTENCE, option_help(out.getvalue(), option), option)


if __name__ == "__main__":
    unittest.main()
