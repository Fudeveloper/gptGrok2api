from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import HTTPException

from api.image_inputs import BROWSER_IMAGE_FETCH_HEADERS, _download_image_url
from utils.helper import _decode_message_image_url


class _FakeResp:
    def __init__(self, status_code: int = 200, content: bytes = b"\x89PNGdata", content_type: str = "image/png") -> None:
        self.status_code = status_code
        self.content = content
        self.headers = {"content-type": content_type, "content-length": str(len(content))}


class DirectFirstImageFetchTest(unittest.TestCase):
    def test_download_image_url_prefers_direct_with_chrome_headers(self) -> None:
        calls: list[dict] = []

        def fake_get(url, **kwargs):
            calls.append({"url": url, **kwargs})
            return _FakeResp(200, b"png-direct", "image/png")

        with (
            patch("api.image_inputs.requests.get", side_effect=fake_get),
            patch("api.image_inputs.proxy_settings.should_skip_ssl_verify", return_value=False),
            patch("api.image_inputs.proxy_settings.build_session_kwargs", return_value={"proxy": "http://proxy:7901"}),
        ):
            data, name, mime = _download_image_url("https://img.example.com/product.png")

        self.assertEqual(data, b"png-direct")
        self.assertEqual(name, "product.png")
        self.assertEqual(mime, "image/png")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("proxy", calls[0])
        self.assertNotIn("proxies", calls[0])
        self.assertEqual(calls[0]["headers"]["User-Agent"], BROWSER_IMAGE_FETCH_HEADERS["User-Agent"])
        self.assertEqual(calls[0]["headers"]["Accept"], BROWSER_IMAGE_FETCH_HEADERS["Accept"])

    def test_download_image_url_falls_back_to_proxy_on_exception(self) -> None:
        calls: list[dict] = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("curl: (35) BoringSSL SSL_connect: Connection closed abruptly")
            return _FakeResp(200, b"png-proxy", "image/png")

        with (
            patch("api.image_inputs.requests.get", side_effect=fake_get),
            patch("api.image_inputs.proxy_settings.should_skip_ssl_verify", return_value=False),
            patch("api.image_inputs.proxy_settings.build_session_kwargs", return_value={"proxy": "http://proxy:7901"}),
        ):
            data, _, mime = _download_image_url("https://img.example.com/p.png")

        self.assertEqual(data, b"png-proxy")
        self.assertEqual(mime, "image/png")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("proxy", calls[0])
        self.assertEqual(calls[1]["proxy"], "http://proxy:7901")

    def test_download_image_url_falls_back_to_proxy_on_non_2xx(self) -> None:
        calls: list[dict] = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _FakeResp(403, b"forbidden", "text/plain")
            return _FakeResp(200, b"png-after-403", "image/png")

        with (
            patch("api.image_inputs.requests.get", side_effect=fake_get),
            patch("api.image_inputs.proxy_settings.should_skip_ssl_verify", return_value=False),
            patch("api.image_inputs.proxy_settings.build_session_kwargs", return_value={"proxy": "http://proxy:7901"}),
        ):
            data, _, _ = _download_image_url("https://img.example.com/p.png")

        self.assertEqual(data, b"png-after-403")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["proxy"], "http://proxy:7901")

    def test_download_image_url_no_proxy_raises_400_after_single_attempt(self) -> None:
        calls: list[dict] = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            raise RuntimeError("connect failed")

        with (
            patch("api.image_inputs.requests.get", side_effect=fake_get),
            patch("api.image_inputs.proxy_settings.should_skip_ssl_verify", return_value=False),
            patch("api.image_inputs.proxy_settings.build_session_kwargs", return_value={}),
        ):
            with self.assertRaises(HTTPException) as ctx:
                _download_image_url("https://img.example.com/p.png")

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(len(calls), 1)

    def test_helper_decode_message_image_url_direct_then_proxy(self) -> None:
        calls: list[dict] = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _FakeResp(403, b"blocked", "text/plain")
            return _FakeResp(200, b"vision-png", "image/png")

        with (
            patch("utils.helper.requests.get", side_effect=fake_get),
            patch("utils.helper.proxy_settings.should_skip_ssl_verify", return_value=False),
            patch("utils.helper.proxy_settings.build_session_kwargs", return_value={"proxy": "http://proxy:7902"}),
        ):
            result = _decode_message_image_url({"url": "https://img.example.com/v.png"})

        self.assertEqual(result, (b"vision-png", "image/png"))
        self.assertEqual(len(calls), 2)
        self.assertNotIn("proxy", calls[0])
        self.assertIn("Chrome/131.0.0.0", calls[0]["headers"]["User-Agent"])
        self.assertEqual(calls[1]["proxy"], "http://proxy:7902")


if __name__ == "__main__":
    unittest.main()
