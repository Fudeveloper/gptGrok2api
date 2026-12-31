from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

from services.config import (
    _normalize_image_storage_settings,
    _validate_image_storage_settings,
    config,
)
from services.image_storage_service import ImageStorageService, S3ImageClient


class _FakeResponse:
    def __init__(self, status_code: int = 200, content: bytes = b"", text: str = "") -> None:
        self.status_code = status_code
        self.content = content
        self.text = text or content.decode("utf-8", errors="ignore")


class _FakeS3Session:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.closed = False

    def request(self, method: str, url: str, headers=None, data=b"", timeout=30.0):
        hdrs = dict(headers or {})
        self.calls.append((method, url, hdrs))
        if method == "PUT":
            self.objects[url] = bytes(data)
            return _FakeResponse(200)
        if method == "GET":
            if url not in self.objects:
                return _FakeResponse(404)
            return _FakeResponse(200, self.objects[url])
        if method == "DELETE":
            if url not in self.objects:
                return _FakeResponse(404)
            self.objects.pop(url, None)
            return _FakeResponse(204)
        return _FakeResponse(405)

    def close(self) -> None:
        self.closed = True


class S3ImageStorageTest(unittest.TestCase):
    def test_config_normalize_and_validate_r2_and_qiniu(self) -> None:
        r2 = _normalize_image_storage_settings({
            "enabled": True,
            "provider": "s3",
            "mode": "s3",
            "s3_endpoint": "https://abc123.r2.cloudflarestorage.com/",
            "s3_region": "auto",
            "s3_bucket": "my-r2-bucket",
            "s3_access_key_id": "ak-r2",
            "s3_secret_access_key": "sk-r2",
            "s3_prefix": "",
            "public_base_url": "https://img.example.com/",
        })
        self.assertEqual(r2["provider"], "s3")
        self.assertEqual(r2["mode"], "s3")
        self.assertEqual(r2["s3_endpoint"], "https://abc123.r2.cloudflarestorage.com")
        self.assertEqual(r2["s3_prefix"], "")
        self.assertEqual(r2["public_base_url"], "https://img.example.com")
        _validate_image_storage_settings(r2)

        qiniu = _normalize_image_storage_settings({
            "enabled": True,
            "provider": "s3",
            "mode": "both",
            "s3_endpoint": "https://s3.cn-east-1.qiniucs.com",
            "s3_region": "cn-east-1",
            "s3_bucket": "qiniu-s3-bucket",
            "s3_access_key_id": "ak-qn",
            "s3_secret_access_key": "sk-qn",
        })
        self.assertEqual(qiniu["s3_prefix"], "chatgpt2api/images")
        _validate_image_storage_settings(qiniu)

        with self.assertRaises(ValueError):
            _validate_image_storage_settings({**qiniu, "s3_endpoint": "not-a-url"})
        with self.assertRaises(ValueError):
            _validate_image_storage_settings({**qiniu, "s3_bucket": ""})

        # Legacy WebDAV config stays backward-compatible
        legacy = _normalize_image_storage_settings({
            "enabled": True,
            "mode": "webdav",
            "webdav_url": "https://dav.example.com/dav/",
            "webdav_password": "secret",
        })
        self.assertEqual(legacy["provider"], "webdav")
        self.assertEqual(legacy["mode"], "webdav")
        _validate_image_storage_settings(legacy)

    def test_s3_client_sigv4_headers_and_qiniu_path_style(self) -> None:
        settings = _normalize_image_storage_settings({
            "enabled": True,
            "provider": "s3",
            "mode": "s3",
            "s3_endpoint": "https://s3.cn-east-1.qiniucs.com",
            "s3_region": "cn-east-1",
            "s3_bucket": "my-bucket",
            "s3_access_key_id": "AK_TEST",
            "s3_secret_access_key": "SK_TEST",
            "s3_prefix": "ecom/img",
        })
        client = S3ImageClient(settings)
        fake = _FakeS3Session()
        client.session = fake

        url = client.put("2026/12/31/demo.png", b"png-bytes", content_type="image/png")
        self.assertEqual(url, "https://s3.cn-east-1.qiniucs.com/my-bucket/ecom/img/2026/12/31/demo.png")
        method, req_url, headers = fake.calls[0]
        self.assertEqual(method, "PUT")
        self.assertEqual(req_url, url)
        self.assertEqual(headers["host"], "s3.cn-east-1.qiniucs.com")
        self.assertIn("/cn-east-1/s3/aws4_request", headers["authorization"])
        self.assertEqual(client.get("2026/12/31/demo.png"), b"png-bytes")
        self.assertTrue(client.delete("2026/12/31/demo.png"))
        self.assertFalse(client.delete("2026/12/31/demo.png"))

        test_res = client.test()
        self.assertTrue(test_res["ok"])
        self.assertTrue(fake.closed)

    def test_service_save_get_list_sync_delete_with_s3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            images_dir.mkdir()
            index_file = root / "image_index.json"
            s3_settings = _normalize_image_storage_settings({
                "enabled": True,
                "provider": "s3",
                "mode": "s3",
                "s3_endpoint": "https://acct.r2.cloudflarestorage.com",
                "s3_region": "auto",
                "s3_bucket": "r2-img",
                "s3_access_key_id": "AK",
                "s3_secret_access_key": "SK",
                "s3_prefix": "",
                "public_base_url": "https://cdn.example.com",
            })
            shared_fake = _FakeS3Session()

            def _make_client(cfg):
                c = S3ImageClient(cfg)
                c.session = shared_fake
                return c

            svc = ImageStorageService(index_file=index_file)
            with (
                patch.object(type(config), "images_dir", new_callable=PropertyMock, return_value=images_dir),
                patch.object(config, "get_image_storage_settings", return_value=s3_settings),
                patch.object(config, "cleanup_old_images", return_value=None),
                patch("services.image_storage_service.S3ImageClient", side_effect=_make_client),
            ):
                stored = svc.save(b"\x89PNG\r\n\x1a\nfake", base_url="http://localhost:38021")
                self.assertEqual(stored.storage, "s3")
                self.assertTrue(stored.url.startswith("https://cdn.example.com/"))
                self.assertFalse(svc.has_local(stored.rel))
                self.assertTrue(svc.exists(stored.rel))
                self.assertEqual(svc.get_bytes(stored.rel), b"\x89PNG\r\n\x1a\nfake")

                listed = svc.list_items("http://localhost:38021")
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["storage"], "s3")
                self.assertTrue(listed[0]["s3"])

                # Local file -> sync_all -> uploads to S3
                local_file = images_dir / "2026" / "12" / "31" / "local_only.png"
                local_file.parent.mkdir(parents=True, exist_ok=True)
                local_file.write_bytes(b"local-png")
                sync_res = svc.sync_all()
                self.assertEqual(sync_res, {"uploaded": 1, "skipped": 0, "failed": 0})
                sync_res2 = svc.sync_all()
                self.assertEqual(sync_res2, {"uploaded": 0, "skipped": 1, "failed": 0})

                self.assertTrue(svc.delete(stored.rel))
                self.assertFalse(svc.exists(stored.rel))


    def test_public_url_s3_prefix_and_fallback(self) -> None:
        svc = ImageStorageService()
        rel = "2026/12/31/demo.png"
        base_url = "https://grokgen2026.kuaidi.ccwu.cc"

        # 1) S3 (mode=s3 and mode=both) + s3_prefix + public_base_url
        for mode in ("s3", "both"):
            cfg = {
                "enabled": True,
                "provider": "s3",
                "mode": mode,
                "s3_prefix": "chatgpt2api/images",
                "public_base_url": "https://cdn.example.com",
            }
            with patch.object(config, "get_image_storage_settings", return_value=cfg):
                self.assertEqual(
                    svc._public_url(rel, base_url),
                    f"https://cdn.example.com/chatgpt2api/images/{rel}",
                )

        # 2) S3 + s3_prefix already included in public_base_url (no double prefix)
        for pub in (
            "https://cdn.example.com/chatgpt2api/images",
            "https://cdn.example.com/chatgpt2api/images/",
        ):
            cfg = {
                "enabled": True,
                "provider": "s3",
                "mode": "s3",
                "s3_prefix": "chatgpt2api/images",
                "public_base_url": pub,
            }
            with patch.object(config, "get_image_storage_settings", return_value=cfg):
                self.assertEqual(
                    svc._public_url(rel, base_url),
                    f"https://cdn.example.com/chatgpt2api/images/{rel}",
                )

        # 3) S3 + empty s3_prefix + public_base_url
        cfg_empty_prefix = {
            "enabled": True,
            "provider": "s3",
            "mode": "s3",
            "s3_prefix": "",
            "public_base_url": "https://cdn.example.com",
        }
        with patch.object(config, "get_image_storage_settings", return_value=cfg_empty_prefix):
            self.assertEqual(
                svc._public_url(rel, base_url),
                f"https://cdn.example.com/{rel}",
            )

        # 4) S3 + empty public_base_url -> fallback to {base_url}/images/{rel}
        cfg_empty_pub = {
            "enabled": True,
            "provider": "s3",
            "mode": "s3",
            "s3_prefix": "chatgpt2api/images",
            "public_base_url": "",
        }
        with patch.object(config, "get_image_storage_settings", return_value=cfg_empty_pub):
            self.assertEqual(
                svc._public_url(rel, base_url),
                f"{base_url}/images/{rel}",
            )

        # Guard: WebDAV ignores s3_prefix
        cfg_webdav = {
            "enabled": True,
            "provider": "webdav",
            "mode": "webdav",
            "s3_prefix": "chatgpt2api/images",
            "public_base_url": "https://cdn.example.com",
        }
        with patch.object(config, "get_image_storage_settings", return_value=cfg_webdav):
            self.assertEqual(
                svc._public_url(rel, base_url),
                f"https://cdn.example.com/{rel}",
            )

    def test_service_save_jpeg_and_webp_content_type_and_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images_dir = root / "images"
            images_dir.mkdir()
            index_file = root / "image_index.json"
            s3_settings = _normalize_image_storage_settings({
                "enabled": True,
                "provider": "s3",
                "mode": "s3",
                "s3_endpoint": "https://acct.r2.cloudflarestorage.com",
                "s3_region": "auto",
                "s3_bucket": "r2-img",
                "s3_access_key_id": "AK",
                "s3_secret_access_key": "SK",
                "s3_prefix": "chatgpt2api/images",
                "public_base_url": "https://cdn.example.com",
            })
            shared_fake = _FakeS3Session()

            def _make_client(cfg, _prov=None):
                c = S3ImageClient(cfg)
                c.session = shared_fake
                return c

            svc = ImageStorageService()
            with (
                patch("services.image_storage_service.IMAGE_INDEX_FILE", index_file),
                patch.object(type(config), "images_dir", new=property(lambda _self: images_dir)),
                patch.object(config, "cleanup_old_images"),
                patch.object(config, "get_image_storage_settings", return_value=s3_settings),
                patch.object(svc, "_remote_client", side_effect=_make_client),
            ):
                jpg_stored = svc.save(b"\xff\xd8\xff\xe0fakejpg", ext=".jpg", content_type="image/jpeg")
                self.assertTrue(jpg_stored.rel.endswith(".jpg"))
                self.assertTrue(jpg_stored.url.endswith(".jpg"))
                method, url, headers = shared_fake.calls[-1]
                self.assertEqual(method, "PUT")
                self.assertTrue(url.endswith(".jpg"))
                self.assertEqual(headers["content-type"], "image/jpeg")
                self.assertNotIn("content-disposition", headers)

                webp_stored = svc.save(b"RIFF\x00\x00\x00\x00WEBPfake", ext=".webp", content_type="image/webp")
                self.assertTrue(webp_stored.rel.endswith(".webp"))
                self.assertEqual(shared_fake.calls[-1][2]["content-type"], "image/webp")

                png_stored = svc.save(b"\x89PNGfakepng")
                self.assertTrue(png_stored.rel.endswith(".png"))
                self.assertEqual(shared_fake.calls[-1][2]["content-type"], "image/png")

                from services.image_storage_service import content_type_for_image_path
                self.assertEqual(content_type_for_image_path(jpg_stored.rel), "image/jpeg")
                self.assertEqual(content_type_for_image_path(webp_stored.rel), "image/webp")
                self.assertEqual(content_type_for_image_path(png_stored.rel), "image/png")


if __name__ == "__main__":
    unittest.main()
