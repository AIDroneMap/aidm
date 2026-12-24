# Builds small ExternalProject trees with SuperBuild/cmake/PinnedArchives.cmake
# against a local HTTP server that refuses downloads.
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]


def archive():
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        info = tarfile.TarInfo("lib/hello.txt")
        info.size = 6
        tar.addfile(info, io.BytesIO(b"hello\n"))
    return data.getvalue()


@unittest.skipUnless(shutil.which("cmake"), "CMake is required for SuperBuild tests")
class TestPinnedArchives(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.archive = archive()
        self.sha256 = hashlib.sha256(self.archive).hexdigest()
        self.env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}

    def serve(self, *answers):
        """Serve the answers in order, then the last one again. A number is an
        HTTP error, bytes are the body. Returns the URL and the request list."""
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
        return f"http://127.0.0.1:{server.server_port}/lib-1.0.tar.gz", requests

    def cmake(self, *args):
        return subprocess.run(["cmake", *map(str, args)], cwd=self.work, env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)

    def configure(self, url, pin):
        source = self.work / "source"
        source.mkdir()
        (source / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.28)\n"
            "project(Archives NONE)\n"
            f'include("{ROOT / "SuperBuild/cmake/PinnedArchives.cmake"}")\n'
            "ExternalProject_Add(cloned GIT_REPOSITORY https://example.com/cloned.git GIT_TAG 1)\n"
            "set_target_properties(cloned PROPERTIES EXCLUDE_FROM_ALL ON)\n"
            f"ExternalProject_Add(lib URL {url} {pin}\n"
            '  SOURCE_DIR "${CMAKE_BINARY_DIR}/lib-source"\n'
            '  CONFIGURE_COMMAND "" BUILD_COMMAND "" INSTALL_COMMAND "")\n'
            "aidm_fetch_pinned_archives(0 0 0)\n")
        return self.cmake("-S", source, "-B", self.work / "build")

    def build(self, url):
        result = self.configure(url, f"URL_HASH SHA256={self.sha256}")
        self.assertEqual(result.returncode, 0, result.stdout)
        return self.cmake("--build", self.work / "build")

    def test_refused_download_is_tried_again(self):
        url, requests = self.serve(429, 503, self.archive)
        result = self.build(url)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.work / "build/lib-source/hello.txt").read_text(), "hello\n")
        # ExternalProject used the fetched archive and downloaded nothing.
        self.assertEqual(len(requests), 3)

    def test_damaged_download_is_tried_again(self):
        url, requests = self.serve(b"rate limited", self.archive)
        result = self.build(url)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(requests), 2)

    def test_download_that_is_always_refused_stops_the_build(self):
        url, requests = self.serve(429)
        result = self.build(url)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("lib: every attempt to download the archive failed", result.stdout)
        self.assertIn("HTTP 429", result.stdout)
        self.assertEqual(len(requests), 4)

    def test_changed_archive_stops_the_build(self):
        url, _ = self.serve(b"another archive")
        result = self.build(url)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"the recipe pins {self.sha256}", " ".join(result.stdout.split()))

    def test_url_without_a_sha256_stops_the_configure_step(self):
        for pin in ("", "URL_HASH MD5=" + "0" * 32, "URL_MD5 " + "0" * 32,
                    "URL_HASH SHA256=" + "0" * 63):
            with self.subTest(pin=pin):
                shutil.rmtree(self.work / "source", ignore_errors=True)
                shutil.rmtree(self.work / "build", ignore_errors=True)
                result = self.configure("https://example.com/lib-1.0.tar.gz", pin)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("lib: https://example.com/lib-1.0.tar.gz", result.stdout)

    def test_every_archive_of_the_superbuild_is_fetched_by_its_pin(self):
        result = self.cmake("-S", ROOT / "SuperBuild", "-B", self.work / "build",
                            f"-DSB_SOURCE_DIR={self.work / 'deps'}",
                            f"-DSB_BINARY_DIR={self.work / 'dep-build'}",
                            f"-DSB_DOWNLOAD_DIR={self.work / 'downloads'}",
                            f"-DSB_INSTALL_DIR={self.work / 'install'}",
                            "-DODM_BUILD_OpenCV=ON", "-DODM_BUILD_Ceres=ON",
                            "-DODM_BUILD_GFlags=ON")
        self.assertEqual(result.returncode, 0, result.stdout)
        scripts = {path.stem for path in (self.work / "dep-build").glob("*/stamp/fetch-*.cmake")}
        self.assertEqual(scripts, {"fetch-abseil", "fetch-ceres", "fetch-exiftool",
                                   "fetch-laszip", "fetch-obj2tiles", "fetch-opencv"})


if __name__ == "__main__":
    unittest.main()
