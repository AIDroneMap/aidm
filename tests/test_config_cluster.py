import os
import unittest
from unittest import mock
from urllib.parse import urlsplit

from modules import config
from modules import osfm
from modules import remote
from modules import system


class TestClusterUrlAllowed(unittest.TestCase):
    def test_table(self):
        cases = [
            # (name, url, allowlist, expected)
            ("unset", "http://node.example.com", None, False),
            ("empty", "http://node.example.com", "", False),
            ("whitespace only", "http://node.example.com", " ,  , ", False),
            ("non-matching host", "http://other.example.com", "node.example.com", False),
            ("non-matching port", "http://node.example.com:3000", "node.example.com", False),
            ("non-matching explicit port", "http://node.example.com:3001", "node.example.com:3000", False),
            ("ftp refused", "ftp://node.example.com", "node.example.com", False),
            ("ftps refused", "ftps://node.example.com", "node.example.com", False),
            ("scheme mismatch in entry", "http://node.example.com:3000", "https://node.example.com:3000", False),
            ("ftp entry ignored", "http://node.example.com", "ftp://node.example.com", False),
            ("invalid port in url", "http://node.example.com:99999", "node.example.com", False),
            ("invalid port in entry ignored", "http://node.example.com:3000", "node.example.com:abc, node.example.com:3000", True),
            ("entry with path ignored", "http://node.example.com:3000", "node.example.com:3000/api", False),
            ("entry with query ignored", "http://node.example.com:3000", "node.example.com:3000?a=1", False),
            ("entry with userinfo ignored", "http://node.example.com:3000", "user@node.example.com:3000", False),
            ("http default port", "http://node.example.com", "node.example.com", True),
            ("http explicit default port", "http://node.example.com:80", "node.example.com", True),
            ("https default port", "https://node.example.com", "node.example.com", True),
            ("https explicit default port", "https://node.example.com:443", "node.example.com", True),
            ("https does not match http scheme entry", "https://node.example.com", "http://node.example.com", False),
            ("case insensitive host", "http://NODE.EXAMPLE.COM:3000", "node.example.com:3000", True),
            ("case insensitive entry", "http://node.example.com:3000", "NODE.EXAMPLE.COM:3000", True),
            ("host and port with query token", "http://node.example.com:3000/?token=fake-for-tests-abc123", "node.example.com:3000", True),
            ("https on port 443 with trailing slash", "https://node.example.com:443/?token=fake-for-tests-abc123", "https://node.example.com:443/", True),
            ("https on non-443 port refused with scheme entry", "https://node.example.com:8443/?token=fake-for-tests-abc123", "https://node.example.com:8443/", False),
            ("https on non-443 port refused with host port entry", "https://node.example.com:8443", "node.example.com:8443", False),
            ("http on port 443 refused with scheme entry", "http://node.example.com:443", "http://node.example.com:443", False),
            ("http on port 443 refused with host port entry", "http://node.example.com:443", "node.example.com:443", False),
            ("malformed bracketed entries ignored before valid entry", "http://node.example.com:3000", "[::1, ], node:3000], node.example.com:3000", True),
            ("malformed bracketed entries only", "http://node.example.com:3000", "[::1, ], node:3000]", False),
            ("malformed bracketed url", "http://[::1/?token=fake-for-tests-bad001", "node.example.com", False),
            ("malformed closing bracket url", "http://node:3000]/", "node:3000", False),
            ("comma list with whitespace", "http://b.example.com:3000", " a.example.com , , b.example.com:3000 ", True),
            ("non-string url", None, "node.example.com", False),
            ("missing scheme url", "node.example.com:3000", "node.example.com:3000", False),
            ("ipv6 literal", "http://[::1]:3000", "[::1]:3000", True),
        ]
        for name, url, allowlist, expected in cases:
            with self.subTest(name=name):
                environ = {} if allowlist is None else {"AIDM_ALLOWED_CLUSTER_HOSTS": allowlist}
                self.assertEqual(config.cluster_url_allowed(url, environ=environ), expected)

    def test_refusal_message_omits_query_token(self):
        token = "fake-for-tests-xyz789"
        url = "http://user:pass@node.example.com:3000/?token=" + token
        message = config.cluster_host_not_allowed_message(url)
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS", message)
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS=node.example.com:3000", message)
        self.assertNotIn(token, message)
        self.assertNotIn("token", message)
        self.assertNotIn("user", message)
        self.assertNotIn("pass", message)

    def test_refusal_message_for_non_http_scheme_omits_query_token(self):
        token = "fake-for-tests-xyz789"
        url = "ftp://node.example.com/?token=" + token
        message = config.cluster_host_not_allowed_message(url)
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS", message)
        self.assertNotIn(token, message)
        self.assertNotIn("token", message)

    def test_refusal_message_formats_ipv6_host_and_port(self):
        message = config.cluster_host_not_allowed_message("http://[::1]:3000")
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS=[::1]:3000", message)

    def test_refusal_message_for_scheme_port_mismatch_omits_query_token(self):
        cases = [
            ("https://node.example.com:8443/?token=fake-for-tests-tls001", "https on port 8443", "fake-for-tests-tls001"),
            ("http://node.example.com:443/?token=fake-for-tests-tls002", "http on port 443", "fake-for-tests-tls002"),
        ]
        for url, expected, token in cases:
            with self.subTest(url=url):
                message = config.cluster_host_not_allowed_message(url)
                self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS", message)
                self.assertIn(expected, message)
                self.assertIn("https only on port 443", message)
                self.assertIn("http on every other port", message)
                self.assertNotIn(token, message)
                self.assertNotIn("token", message)

    def test_refusal_message_for_malformed_url_omits_query_token(self):
        token = "fake-for-tests-bad002"
        message = config.cluster_host_not_allowed_message("http://[::1/?token=" + token)
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS", message)
        self.assertNotIn(token, message)
        self.assertNotIn("token", message)


class TestClusterConfigCli(unittest.TestCase):
    def setUp(self):
        self.old_args = config.args
        config.args = None

    def tearDown(self):
        config.args = self.old_args

    def _run_config(self, url, environ):
        argv = ["--project-path", "/tmp", "project", "--sm-cluster", url]
        with mock.patch.dict(os.environ, environ, clear=True), \
                mock.patch("modules.config.Node.from_url") as from_url, \
                mock.patch("modules.config.log.ERROR") as log_error:
            return from_url, log_error, self._call(argv)

    def _call(self, argv):
        try:
            config.config(argv)
            return None
        except SystemExit as e:
            return e

    def test_refused_when_unset(self):
        token = "fake-for-tests-abc123"
        from_url, log_error, exc = self._run_config(
            "http://node.example.com:3000/?token=" + token,
            {},
        )
        self.assertIsNotNone(exc)
        self.assertEqual(exc.code, 1)
        from_url.assert_not_called()
        log_error.assert_called_once()
        message = log_error.call_args[0][0]
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS=node.example.com:3000", message)
        self.assertNotIn(token, message)

    def test_refused_when_empty(self):
        from_url, log_error, exc = self._run_config(
            "http://node.example.com",
            {"AIDM_ALLOWED_CLUSTER_HOSTS": ""},
        )
        self.assertIsNotNone(exc)
        self.assertEqual(exc.code, 1)
        from_url.assert_not_called()
        message = log_error.call_args[0][0]
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS=node.example.com:80", message)

    def test_refused_when_host_or_port_differs(self):
        token = "fake-for-tests-def456"
        for url, allowlist in (
            ("http://other.example.com:3000/?token=" + token, "node.example.com:3000"),
            ("http://node.example.com:4000/?token=" + token, "node.example.com:3000"),
        ):
            with self.subTest(url=url):
                from_url, log_error, exc = self._run_config(
                    url,
                    {"AIDM_ALLOWED_CLUSTER_HOSTS": allowlist},
                )
                self.assertIsNotNone(exc)
                self.assertEqual(exc.code, 1)
                from_url.assert_not_called()
                message = log_error.call_args[0][0]
                self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS", message)
                self.assertNotIn(token, message)

    def test_refused_for_ftp_and_ftps(self):
        for scheme in ("ftp", "ftps"):
            with self.subTest(scheme=scheme):
                from_url, log_error, exc = self._run_config(
                    scheme + "://node.example.com/?token=fake-for-tests-ftp001",
                    {"AIDM_ALLOWED_CLUSTER_HOSTS": "node.example.com"},
                )
                self.assertIsNotNone(exc)
                self.assertEqual(exc.code, 1)
                from_url.assert_not_called()
                message = log_error.call_args[0][0]
                self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS", message)
                self.assertNotIn("fake-for-tests-ftp001", message)

    def test_accepted_when_listed(self):
        for url, allowlist in (
            ("http://node.example.com", "node.example.com"),
            ("https://node.example.com", "node.example.com"),
            ("http://node.example.com:3000", "node.example.com:3000"),
            ("http://node.example.com:3000/?token=fake-for-tests-ok0001", " a.example.com , node.example.com:3000 "),
        ):
            with self.subTest(url=url, allowlist=allowlist):
                from_url, log_error, exc = self._run_config(
                    url,
                    {"AIDM_ALLOWED_CLUSTER_HOSTS": allowlist},
                )
                self.assertIsNone(exc)
                log_error.assert_not_called()
                from_url.assert_called_once_with(url)
                from_url.return_value.info.assert_called_once_with()

    def test_submodel_argv_omits_sm_cluster(self):
        url = "http://node.example.com:3000/?token=fake-for-tests-sub001"
        from_url, _, exc = self._run_config(
            url,
            {"AIDM_ALLOWED_CLUSTER_HOSTS": "node.example.com:3000"},
        )
        self.assertIsNone(exc)
        from_url.assert_called_once_with(url)
        submodel_args = osfm.get_submodel_args_dict(config.args)
        self.assertNotIn("sm-cluster", submodel_args)

        # Starting a submodel with the filtered options needs no allowlist.
        argv = osfm.get_submodel_argv(config.args, "/tmp/submodels", "submodel_0000")[1:]
        self.assertNotIn("--sm-cluster", argv)
        config.args = None
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("modules.config.Node.from_url") as sub_from_url:
            parsed = config.config(argv)
            self.assertIsNone(parsed.sm_cluster)
            sub_from_url.assert_not_called()

    def test_help_names_setting_and_example(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                config.config(["--help"])
        self.assertEqual(cm.exception.code, 0)
        help_text = " ".join(buf.getvalue().split())
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS", help_text)
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS=node.example.com:3000", help_text)

    def test_malformed_entry_does_not_block_valid_entry(self):
        url = "http://node.example.com:3000"
        from_url, log_error, exc = self._run_config(
            url,
            {"AIDM_ALLOWED_CLUSTER_HOSTS": "[::1, ], node:3000], node.example.com:3000"},
        )
        self.assertIsNone(exc)
        log_error.assert_not_called()
        from_url.assert_called_once_with(url)

    def test_real_client_scheme_matches_gate(self):
        def fake_info_response():
            response = mock.Mock()
            response.status_code = 200
            response.headers = {"Content-Type": "application/json"}
            response.json.return_value = {
                "version": "0.4.0",
                "taskQueueCount": 0,
                "totalMemory": 1024,
                "availableMemory": 1024,
                "cpuCores": 4,
                "maxImages": None,
                "maxParallelTasks": 1,
                "engine": "odm",
                "engineVersion": "0.4.0",
            }
            return response

        allowed_cases = [
            ("http://node.example.com:3000/?token=fake-for-tests-real01", "node.example.com:3000", "http", 3000),
            ("https://node.example.com:443/?token=fake-for-tests-real02", "https://node.example.com:443", "https", 443),
            ("https://node.example.com/?token=fake-for-tests-real03", "node.example.com", "https", 443),
        ]
        for url, allowlist, expected_scheme, expected_port in allowed_cases:
            with self.subTest(case="allowed", url=url):
                config.args = None
                with mock.patch.dict(os.environ, {"AIDM_ALLOWED_CLUSTER_HOSTS": allowlist}, clear=True), \
                        mock.patch("pyodm.api.requests.get", return_value=fake_info_response()) as mock_get:
                    config.config(["--project-path", "/tmp", "project", "--sm-cluster", url])
                mock_get.assert_called_once()
                requested = urlsplit(mock_get.call_args[0][0])
                self.assertEqual(requested.scheme, expected_scheme)
                self.assertEqual(requested.hostname, "node.example.com")
                actual_port = requested.port if requested.port is not None else (443 if requested.scheme == "https" else 80)
                self.assertEqual(actual_port, expected_port)

        refused_cases = [
            ("https://node.example.com:8443/?token=fake-for-tests-real04", "https://node.example.com:8443", "https on port 8443"),
            ("http://node.example.com:443/?token=fake-for-tests-real05", "http://node.example.com:443", "http on port 443"),
        ]
        for url, allowlist, expected_text in refused_cases:
            with self.subTest(case="refused", url=url):
                config.args = None
                with mock.patch.dict(os.environ, {"AIDM_ALLOWED_CLUSTER_HOSTS": allowlist}, clear=True), \
                        mock.patch("pyodm.api.requests.get") as mock_get, \
                        mock.patch("modules.config.log.ERROR") as log_error:
                    with self.assertRaises(SystemExit) as cm:
                        config.config(["--project-path", "/tmp", "project", "--sm-cluster", url])
                self.assertEqual(cm.exception.code, 1)
                mock_get.assert_not_called()
                message = log_error.call_args[0][0]
                self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS", message)
                self.assertIn(expected_text, message)
                self.assertNotIn("fake-for-tests", message)


class TestLocalRemoteExecutorGate(unittest.TestCase):
    def test_refused_without_allowlist(self):
        token = "fake-for-tests-lre001"
        url = "http://node.example.com:3000/?token=" + token
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("modules.remote.Node.from_url") as from_url:
            with self.assertRaises(system.ExitException) as cm:
                remote.LocalRemoteExecutor(url)
        from_url.assert_not_called()
        message = str(cm.exception)
        self.assertEqual(message, config.cluster_host_not_allowed_message(url))
        self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS=node.example.com:3000", message)
        self.assertNotIn(token, message)

    def test_allowed_with_matching_allowlist(self):
        url = "http://node.example.com:3000/?token=fake-for-tests-lre002"
        with mock.patch.dict(os.environ, {"AIDM_ALLOWED_CLUSTER_HOSTS": "node.example.com:3000"}, clear=True), \
                mock.patch("modules.remote.Node.from_url") as from_url:
            from_url.return_value.host = "node.example.com"
            from_url.return_value.port = 3000
            from_url.return_value.info.return_value = mock.Mock(engine="odm", engine_version="0.4.0")
            lre = remote.LocalRemoteExecutor(url)
        from_url.assert_called_once_with(url)
        self.assertTrue(lre.node_online)

    def test_refused_for_malformed_url_raises_exit_exception(self):
        token = "fake-for-tests-lre003"
        for url in (
            "http://[::1/?token=" + token,
            "http://node:3000]/?token=" + token,
        ):
            with self.subTest(url=url):
                with mock.patch.dict(os.environ, {"AIDM_ALLOWED_CLUSTER_HOSTS": "node.example.com:3000"}, clear=True), \
                        mock.patch("modules.remote.Node.from_url") as from_url:
                    with self.assertRaises(system.ExitException) as cm:
                        remote.LocalRemoteExecutor(url)
                from_url.assert_not_called()
                self.assertNotIn(token, str(cm.exception))

    def test_refused_for_scheme_port_mismatch_with_real_client(self):
        cases = [
            ("https://node.example.com:8443/?token=fake-for-tests-lre004", "https://node.example.com:8443", "https on port 8443"),
            ("http://node.example.com:443/?token=fake-for-tests-lre005", "http://node.example.com:443", "http on port 443"),
        ]
        for url, allowlist, expected_text in cases:
            with self.subTest(url=url):
                with mock.patch.dict(os.environ, {"AIDM_ALLOWED_CLUSTER_HOSTS": allowlist}, clear=True), \
                        mock.patch("pyodm.api.requests.get") as mock_get:
                    with self.assertRaises(system.ExitException) as cm:
                        remote.LocalRemoteExecutor(url)
                mock_get.assert_not_called()
                self.assertIn("AIDM_ALLOWED_CLUSTER_HOSTS", str(cm.exception))
                self.assertIn(expected_text, str(cm.exception))
                self.assertNotIn("fake-for-tests", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
