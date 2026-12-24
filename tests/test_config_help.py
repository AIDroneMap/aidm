import contextlib
import io
import re
import unittest

from modules import config

EXPECTED_SENTENCE = (
    "If any image is above 42 megapixels, the engine halves the target "
    "resolution of the chosen quality for all images before applying size limits."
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

        for option in ("--feature-quality", "--pc-quality"):
            section = option_help(help_text, option)
            self.assertIn(EXPECTED_SENTENCE, section, option)
            self.assertIn(f"{EXPECTED_SENTENCE} Can be one of:", section, option)


if __name__ == "__main__":
    unittest.main()
