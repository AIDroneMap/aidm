# Exercises download() in scripts/smoke-test.sh against a local HTTP server
# that refuses downloads.
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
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
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.cache = self.work / "cache"
        self.calls = self.work / "calls"
        self.bindir = self.work / "bin"
        self.bindir.mkdir()
        sleep_stub = self.bindir / "sleep"
        sleep_stub.write_text('#!/usr/bin/env bash\necho "sleep $*" >> "$CALLS"\n')
        sleep_stub.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        self.env["PATH"] = f"{self.bindir}{os.pathsep}{self.env['PATH']}"
        self.env["CALLS"] = str(self.calls)
        source = SCRIPT.read_text()
        self.helpers = "\n".join(extract_function(source, name) for name in ("log", "fail", "download"))

    def serve(self, *answers):
        """Serve the answers in order, then repeat the last one. An int is an
        HTTP status, bytes are a 200 body. Returns the URL and request list."""
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                answer = answers[min(len(requests), len(answers) - 1)]
                requests.append(self.path)
                body = b"" if isinstance(answer, int) else answer
                self.send_response(answer if isinstance(answer, int) else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/dataset.zip", requests

    def run_download(self, url, sha256):
        script = f'set -euo pipefail\nCACHE={shlex.quote(str(self.cache))}\n{self.helpers}\ndownload "$1" "$2"\necho "DOWNLOADED=$DOWNLOADED"\n'
        result = subprocess.run(
            ["bash", "-c", script, "smoke-test-download", url, sha256],
            env=self.env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
        sleeps = self.calls.read_text().splitlines() if self.calls.exists() else []
        return result, sleeps

    def test_script_syntax(self):
        result = subprocess.run(["bash", "-n", str(SCRIPT)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("curl"), "curl is required for smoke download tests")
    def test_refused_download_is_tried_again(self):
        data = b"fake zip payload"
        digest = hashlib.sha256(data).hexdigest()
        url, requests = self.serve(403, 403, data)
        result, sleeps = self.run_download(url, digest)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(requests), 3)
        self.assertEqual(sleeps, ["sleep 10", "sleep 20"])
        target = self.cache / digest / "dataset.zip"
        self.assertEqual(target.read_bytes(), data)
        self.assertIn(f"DOWNLOADED={target}", result.stdout)

    @unittest.skipUnless(shutil.which("curl"), "curl is required for smoke download tests")
    def test_download_that_is_always_refused_fails_with_url_and_status(self):
        digest = "0" * 64
        url, requests = self.serve(403)
        result, sleeps = self.run_download(url, digest)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"could not download {url}:", result.stdout)
        self.assertIn("403", result.stdout)
        self.assertEqual(len(requests), 8)
        self.assertEqual(sleeps, ["sleep 10", "sleep 20", "sleep 40", "sleep 60",
                                  "sleep 60", "sleep 60", "sleep 60"])
        self.assertFalse((self.cache / digest / "dataset.zip").exists())
        self.assertEqual(list((self.cache / digest).glob("*.tmp*")), [])

    @unittest.skipUnless(shutil.which("curl"), "curl is required for smoke download tests")
    def test_overlapping_refused_download_does_not_remove_in_progress_file(self):
        first_part = b"first half "
        second_part = b"second half"
        data = first_part + second_part
        digest = hashlib.sha256(data).hexdigest()
        started = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        seen = 0

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                nonlocal seen
                with lock:
                    seen += 1
                    index = seen
                if index == 1:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(first_part)
                    self.wfile.flush()
                    started.set()
                    release.wait(timeout=10)
                    self.wfile.write(second_part)
                    self.wfile.flush()
                else:
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/dataset.zip"

        script = f'set -euo pipefail\nCACHE={shlex.quote(str(self.cache))}\n{self.helpers}\ndownload "$1" "$2"\n'
        first = subprocess.Popen(
            ["bash", "-c", script, "smoke-test-download", url, digest],
            env=self.env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        def cleanup_first():
            release.set()
            if first.poll() is None:
                first.terminate()
                try:
                    first.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    first.kill()
                    first.wait(timeout=5)
            if first.stdout is not None:
                first.stdout.close()

        self.addCleanup(cleanup_first)
        try:
            self.assertTrue(started.wait(timeout=10), "first download did not start")
            second, _ = self.run_download(url, digest)
            self.assertNotEqual(second.returncode, 0, second.stdout)
            self.assertIn("403", second.stdout)
        finally:
            release.set()
        first_out, _ = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 0, first_out)
        target = self.cache / digest / "dataset.zip"
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(list((self.cache / digest).glob("*.tmp*")), [])

    def test_deadline_stops_retries_without_cutting_active_download(self):
        digest = "0" * 64
        url = "http://127.0.0.1/dataset.zip"
        curl_args = self.work / "curl-args"
        script = f"""set -euo pipefail
CACHE={shlex.quote(str(self.cache))}
CURL_ARGS={shlex.quote(str(curl_args))}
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

    @unittest.skipUnless(shutil.which("curl"), "curl is required for smoke download tests")
    def test_active_download_is_not_cut_by_total_limit(self):
        chunks = [b"chunk-0 ", b"chunk-1 ", b"chunk-2 ", b"chunk-3 ", b"chunk-4 ", b"chunk-5 "]
        data = b"".join(chunks)
        digest = hashlib.sha256(data).hexdigest()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                for index, chunk in enumerate(chunks):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    if index < len(chunks) - 1:
                        threading.Event().wait(0.5)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/dataset.zip"

        short_helpers = self.helpers.replace(
            "local deadline=$((SECONDS + 360))",
            "local deadline=$((SECONDS + 2))",
            1,
        )
        self.assertNotEqual(short_helpers, self.helpers)
        script = f'set -euo pipefail\nCACHE={shlex.quote(str(self.cache))}\n{short_helpers}\ndownload "$1" "$2"\necho "DOWNLOADED=$DOWNLOADED"\n'
        result = subprocess.run(
            ["bash", "-c", script, "smoke-test-download", url, digest],
            env=self.env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        target = self.cache / digest / "dataset.zip"
        self.assertEqual(target.read_bytes(), data)
        self.assertIn(f"DOWNLOADED={target}", result.stdout)
        self.assertEqual(list((self.cache / digest).glob("*.tmp*")), [])

    @unittest.skipUnless(shutil.which("curl"), "curl is required for smoke download tests")
    def test_wrong_sha256_fails_with_existing_message(self):
        wrong = b"not the expected archive"
        actual = hashlib.sha256(wrong).hexdigest()
        expected = "f" * 64
        url, requests = self.serve(wrong)
        result, sleeps = self.run_download(url, expected)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        target = self.cache / expected / "dataset.zip"
        self.assertIn(
            f"{target} has SHA-256 {actual}, expected {expected}; removed it, run again to download it again",
            result.stdout,
        )
        self.assertEqual(len(requests), 1)
        self.assertEqual(sleeps, [])
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
