from __future__ import annotations

import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from services.openai_backend_api import OpenAIBackendAPI


class _FakeResp:
    def __init__(self, status_code: int = 200, content: bytes = b"img-bytes", payload: dict | None = None) -> None:
        self.status_code = status_code
        self.content = content
        self._payload = payload or {}
        self.text = ""
        self.headers = {}

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, proxies=None) -> None:
        self.proxies = proxies or {}
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return _FakeResp(200, b"via-proxy-get")

    def put(self, url, **kwargs):
        self.calls.append(("PUT", url, kwargs))
        return _FakeResp(201, b"via-proxy-put")

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if url.endswith("/backend-api/files"):
            return _FakeResp(200, payload={"file_id": "file_abc", "upload_url": "https://blob.example.com/sas"})
        return _FakeResp(200, payload={"ok": True})


def _make_backend(proxy_url: str = "http://mihomo:7901") -> OpenAIBackendAPI:
    api = object.__new__(OpenAIBackendAPI)
    api.base_url = "https://chatgpt.com"
    api.access_token = "tok"
    api.user_agent = "Mozilla/5.0"
    api.proxy_profile = SimpleNamespace(proxy_url=proxy_url) if proxy_url else None
    api.session = _FakeSession(proxies={"https": proxy_url} if proxy_url else {})
    api.session.headers = {}
    api._closed = True
    return api


class OpenAIBackendSpeedupTest(unittest.TestCase):
    def test_resolve_image_urls_dedups_matching_file_and_sediment_id(self) -> None:
        api = _make_backend()
        file_calls: list[str] = []
        attach_calls: list[tuple[str, str]] = []

        def fake_file_url(fid: str) -> str:
            file_calls.append(fid)
            return f"https://cdn.example.com/{fid}.png"

        def fake_attach_url(cid: str, aid: str) -> str:
            attach_calls.append((cid, aid))
            return f"https://cdn.example.com/attach/{aid}.png"

        with (
            patch.object(api, "_get_file_download_url", side_effect=fake_file_url),
            patch.object(api, "_get_attachment_download_url", side_effect=fake_attach_url),
        ):
            urls = api._resolve_image_urls(
                "conv-1",
                ["file_0000123"],
                ["sediment://file_0000123", "file_0000123"],
            )

        self.assertEqual(urls, ["https://cdn.example.com/file_0000123.png"])
        self.assertEqual(file_calls, ["file_0000123"])
        self.assertEqual(attach_calls, [])

    def test_resolve_image_urls_falls_back_to_sediment_when_file_url_fails(self) -> None:
        api = _make_backend()
        with (
            patch.object(api, "_get_file_download_url", side_effect=RuntimeError("boom")),
            patch.object(api, "_get_attachment_download_url", return_value="https://cdn.example.com/attach.png") as mock_att,
        ):
            urls = api._resolve_image_urls("conv-1", ["file_0000123"], ["file_0000123"])

        self.assertEqual(urls, ["https://cdn.example.com/attach.png"])
        mock_att.assert_called_once_with("conv-1", "file_0000123")

    def test_download_image_bytes_direct_then_proxy_fallback(self) -> None:
        api = _make_backend()
        with (
            patch("services.openai_backend_api.proxy_settings.should_skip_ssl_verify", return_value=False),
            patch("services.openai_backend_api.requests.request", return_value=_FakeResp(200, b"direct-png")) as mock_req,
        ):
            imgs = api.download_image_bytes(["https://files.oaiusercontent.com/pic.png"])

        self.assertEqual(imgs, [b"direct-png"])
        mock_req.assert_called_once()
        self.assertEqual(api.session.calls, [])

        with (
            patch("services.openai_backend_api.proxy_settings.should_skip_ssl_verify", return_value=False),
            patch("services.openai_backend_api.requests.request", side_effect=RuntimeError("timeout")),
        ):
            imgs_fb = api.download_image_bytes(["https://files.oaiusercontent.com/pic2.png"])

        self.assertEqual(imgs_fb, [b"via-proxy-get"])
        self.assertEqual(len(api.session.calls), 1)
        self.assertEqual(api.session.calls[0][0], "GET")

    def test_upload_image_blob_put_direct_then_proxy_fallback(self) -> None:
        import base64

        buf = BytesIO()
        Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        api = _make_backend()
        with (
            patch.object(api, "_headers", return_value={}),
            patch("services.openai_backend_api.proxy_settings.should_skip_ssl_verify", return_value=False),
            patch("services.openai_backend_api.requests.request", return_value=_FakeResp(201, b"")) as mock_req,
        ):
            meta = api._upload_image(b64, "test.png")

        self.assertEqual(meta["file_id"], "file_abc")
        self.assertEqual(mock_req.call_args.args[0], "PUT")
        self.assertFalse(any(m == "PUT" for m, _, _ in api.session.calls))

        api2 = _make_backend()
        with (
            patch.object(api2, "_headers", return_value={}),
            patch("services.openai_backend_api.proxy_settings.should_skip_ssl_verify", return_value=False),
            patch("services.openai_backend_api.requests.request", return_value=_FakeResp(403, b"denied")),
        ):
            api2._upload_image(b64, "test.png")

        self.assertTrue(any(m == "PUT" for m, _, _ in api2.session.calls))

    def test_poll_image_results_skips_tasks_on_first_hit_and_subtracts_sse_wait(self) -> None:
        api = _make_backend()
        order: list[str] = []
        sleeps: list[float] = []

        def fake_get_conv(_cid: str):
            order.append("conversation")
            return {"mapping": {}}

        def fake_tasks(**_kwargs):
            order.append("tasks")
            return []

        from services.openai_backend_api import config as api_config
        with (
            patch.object(type(api_config), "image_poll_initial_wait_secs", new=property(lambda _self: 3.0)),
            patch.object(type(api_config), "image_poll_interval_secs", new=property(lambda _self: 2.5)),
            patch.object(type(api_config), "image_check_before_hit_enabled", new=property(lambda _self: False)),
            patch.object(type(api_config), "image_settle_enabled", new=property(lambda _self: False)),
            patch("services.openai_backend_api.random.uniform", return_value=0.0),
            patch("services.openai_backend_api.time.sleep", side_effect=lambda s: sleeps.append(s)),
            patch.object(api, "_get_conversation", side_effect=fake_get_conv),
            patch.object(api, "_query_backend_tasks", side_effect=fake_tasks),
            patch.object(api, "_conversation_poll_snapshot", return_value=({}, "")),
            patch.object(api, "_extract_image_tool_records", return_value=[{"file_ids": ["file_1"], "sediment_ids": []}]),
        ):
            fids, _ = api._poll_image_results("conv-1", timeout_secs=30, elapsed_sse_secs=5.0)

        self.assertEqual(fids, ["file_1"])
        self.assertEqual(order, ["conversation"])
        self.assertEqual(sleeps, [0.5])


if __name__ == "__main__":
    unittest.main()
