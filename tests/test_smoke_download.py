# Exercises scripts/smoke-test.sh syntax and the download() retry deadline
# without requiring curl, so these tests run inside the published CPU image.
# The tests that call the real curl live in
# .github/scripts/test_smoke_download_curl.py and run on the CI runner.
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "smoke-test.sh"


def extract_function(source, name):
    """Return the shell function definition named name from source."""
    match = re.search(rf"^{re.escape(name)}\(\) \{{\n.*?^\}}\n", source, re.MULTILINE | re.DOTALL)
    if not match:
        raise AssertionError(f"Function {name}() not found in {SCRIPT}")
    return match.group(0)


class TestSmokeDownload(unittest.TestCase):
    # The scripts unset SECONDS because it is then a plain variable, which only
    # the stub of sleep moves. As the clock of the shell it also moves with the
    # time that the script takes.

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.cache = self.work / "cache"
        self.calls = self.work / "calls"
        self.env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        self.env["CALLS"] = str(self.calls)
        source = SCRIPT.read_text()
        self.helpers = "\n".join(extract_function(source, name) for name in ("log", "fail", "download"))

    def test_script_syntax(self):
        result = subprocess.run(["bash", "-n", str(SCRIPT)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_deadline_stops_retries_without_cutting_active_download(self):
        digest = "0" * 64
        url = "http://127.0.0.1/dataset.zip"
        curl_args = self.work / "curl-args"
        script = f"""set -euo pipefail
CACHE={shlex.quote(str(self.cache))}
CURL_ARGS={shlex.quote(str(curl_args))}
unset SECONDS
SECONDS=0
sleep_count=0
sleep() {{
    echo "sleep $*" >> "$CALLS"
    sleep_count=$((sleep_count + 1))
    if [ "$sleep_count" -eq 1 ]; then
        SECONDS=$((SECONDS + $1 + 190))
    else
        SECONDS=$((SECONDS + $1 + 110))
    fi
}}
curl() {{
    printf '%s\\n' "$*" >> "$CURL_ARGS"
    echo "curl: (22) The requested URL returned error: 403"
    return 22
}}
{self.helpers}
download "$1" "$2"
"""
        result = subprocess.run(
            ["bash", "-c", script, "smoke-test-download", url, digest],
            env=self.env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"could not download {url}:", result.stdout)
        self.assertIn("403", result.stdout)
        sleeps = self.calls.read_text().splitlines() if self.calls.exists() else []
        attempts = curl_args.read_text().splitlines()
        self.assertEqual(sleeps, ["sleep 10", "sleep 20"])
        self.assertEqual(len(attempts), 3)
        for args in attempts:
            tokens = args.split()
            self.assertNotIn("--max-time", tokens)
            self.assertNotIn("-m", tokens)
            self.assertIn("--connect-timeout", tokens)
            self.assertEqual(tokens[tokens.index("--speed-time") + 1], "60")
            self.assertEqual(tokens[tokens.index("--speed-limit") + 1], "1")
        self.assertEqual(list((self.cache / digest).glob("*.tmp*")), [])

    def test_no_new_try_starts_once_sleep_reaches_deadline(self):
        digest = "0" * 64
        url = "http://127.0.0.1/dataset.zip"
        curl_args = self.work / "curl-args-boundary"
        script = f"""set -euo pipefail
CACHE={shlex.quote(str(self.cache))}
CURL_ARGS={shlex.quote(str(curl_args))}
unset SECONDS
SECONDS=0
sleep() {{
    echo "sleep $*" >> "$CALLS"
    SECONDS=360
}}
curl() {{
    printf '%s\\n' "$*" >> "$CURL_ARGS"
    echo "curl: (22) The requested URL returned error: 403"
    return 22
}}
{self.helpers}
download "$1" "$2"
"""
        result = subprocess.run(
            ["bash", "-c", script, "smoke-test-download", url, digest],
            env=self.env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"could not download {url}:", result.stdout)
        self.assertEqual(self.calls.read_text().splitlines(), ["sleep 10"])
        self.assertEqual(len(curl_args.read_text().splitlines()), 1)
        self.assertEqual(list((self.cache / digest).glob("*.tmp*")), [])


if __name__ == "__main__":
    unittest.main()
