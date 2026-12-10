"""Offline checks for authenticated metadata requests across redirects."""
import os
import unittest
from unittest.mock import patch
from urllib.request import HTTPRedirectHandler

import harvest


class MetadataRedirectTests(unittest.TestCase):
    def setUp(self):
        self.client = harvest.Client({
            "run_seconds": 30, "max_requests": 100, "request_interval": 0, "request_timeout": 2,
        })
        self.handler, = [h for h in self.client.opener.handlers if isinstance(h, HTTPRedirectHandler)]

    def test_metadata_redirects_do_not_forward_credentials_to_another_origin(self):
        secret = "synthetic-credential"
        for name, variable, header in (
            ("semantic_scholar", "SEMANTIC_SCHOLAR_API_KEY", "X-api-key"),
            ("opencitations", "OPENCITATIONS_TOKEN", "Authorization"),
        ):
            with patch.dict(os.environ, {variable: secret}):
                provider = harvest.Provider(name, self.client, {})
            for target in ("https://other.example/next", "http://api.example/next",
                           "https://api.example:444/next", "https://account@api.example/next",
                           "https://api.example:0/next", "https://api.example:invalid/next"):
                with self.subTest(provider=name, target=target):
                    def redirect(request, timeout):
                        self.assertEqual(request.get_header(header), secret)
                        self.handler.redirect_request(request, None, 302, "", {}, target)
                        self.fail("unexpected redirect")
                    with patch.object(self.client.opener, "open", side_effect=redirect):
                        with self.assertRaises(harvest.SearchError) as error:
                            provider.get("https://api.example/start")
                    self.assertNotIn(secret, str(error.exception))

    def test_same_https_origin_can_change_path(self):
        request = harvest.Request("https://api.example/start")
        target = "https://API.example:443/next"
        redirected = self.handler.redirect_request(request, None, 302, "", {}, target)
        self.assertEqual(redirected.full_url, target)


if __name__ == "__main__":
    unittest.main()
